#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0803-P2 real proof: the local_nvidia provider's durable, exclusive device lease on a live
PostgreSQL 16.

Migration 0044 runs (upgrade head, downgrade -1, upgrade head). Everything below runs as the
restricted `sovra_app` role unless it says "as the owner":

- catalog: `compute_device_leases` has row-level security ENABLED and FORCED, one `tenant_isolation`
  policy, SELECT, a COLUMN-level INSERT on every column but `fencing_epoch` (0058: an INSERT naming
  an epoch is a permission error) and a COLUMN-level UPDATE on `state` / `released_at` only (no
  DELETE, no TRUNCATE, no UPDATE of any identity column), usage of the epoch sequence;
- end to end through the REAL provider -> `SqlLeaseStore` -> database: `provision` leases the
  qualified device; the same holder replays it; a different request from the same holder is
  `holder_conflict`; ANOTHER organization asking for the same single device is `device_busy` (the
  unique index is enforced across tenants while row-level security hides the row), cannot read it
  (`lease_not_found`) and cannot terminate it; `terminate` (FTF-0802-F1) refuses another holder
  (`lease_holder_mismatch`) or epoch (`stale_epoch`), is BLOCKED -- the row stays active, no release
  audit -- with no trainer store, a fresh lease with no recorded trainer (`lease_not_expired`, the
  database clock), an unreadable trainer store, a trainer not verified gone or on another host, a
  device this host does not list, an unreadable nvidia-smi, or a device still in use; it releases
  once, only after the trainer recorded in the REAL 0058 trainer table is killed and verified gone
  and the device is idle (nvidia-smi and the kill are simulated, CLAUDE.md "GPU evidence until
  release"), and replays; the next lease on the freed device carries a strictly larger epoch;
- store release bound to holder + epoch: a wrong holder is `lease_holder_mismatch`, a stale epoch
  `stale_epoch`, active or released, and neither changes the row or writes an audit row;
- store level on a two-device machine: devices are tried in index order and a busy one is skipped;
- real concurrency (8 threads, separate connections): one device, 8 distinct holders -> exactly one
  lease and seven `device_busy`; one holder x 8 -> one lease and seven replays, never two rows;
- tampering as `sovra_app`: UPDATE of an identity column, DELETE, reactivating a released lease,
  inserting a row for another organization, reading without or under the wrong tenant -> refused or
  0 rows; as the owner: the one-way trigger still refuses; CHECK constraints and the cross-tenant
  unique index refuse bad rows;
- audit rows are written in the mutation's transaction and are content-free;
- the real worker entry (`python -m workers.training device-lease ...`) as a subprocess against this
  database: `status` works with no GPU on this machine; `terminate` needs `--holder-ref` and
  `--fencing-epoch`, refuses a wrong one, and on this GPU-less machine is BLOCKED
  `gpu_probe_unreadable` (the real nvidia-smi) and releases nothing; `provision` exits 3 with
  BLOCKED (`blocked_external`) and writes no row.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0803_p2_device_leases.py`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))
sys.path.insert(0, str(ROOT / "tests" / "tasks"))

import test_ftf_0705 as t5  # noqa: E402  (FTF-0705's recorded host double)
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from test_ftf_0803 import FakeKill, TermHost  # noqa: E402  (scripted nvidia-smi for terminate)
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training.device_lease_binding import SqlLeaseStore  # noqa: E402
from workers.training.heartbeat_binding import SqlTrainerFacts  # noqa: E402
from workers.training.process_identity import TrainerIdentity  # noqa: E402

from app.auth.organization_workspace_schema import APP_ROLE_NAME, Organization  # noqa: E402
from app.compute import device_lease_store as store  # noqa: E402
from app.compute.lease_heartbeat_store import HeartbeatSettings  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402

CID = "FTF-0803-P2"
FAILURES: list[str] = []
CHECKS = [0]
GIB = 1024**3
TABLE = "compute_device_leases"
ACTOR = store.DeviceLeaseActor("worker", "training-worker", "req-p2")


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} device lease real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} device lease real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(
            f"BLOCKED_EXTERNAL: {name} is not set -- this proof needs a live Postgres.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def _app_role_url(migration_url: str, app_password: str) -> str:
    parts = urlsplit(migration_url)
    netloc = f"{APP_ROLE_NAME}:{app_password}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _alembic(args: list[str], database_url: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "SOVRA_DATABASE_URL": database_url}
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(API_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )


class Env:
    def __init__(self, owner: Any, factory: Any) -> None:
        self.owner = owner
        self.factory = factory

    def rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        with self.owner.connect() as conn:
            return [dict(r) for r in conn.execute(text(sql), params).mappings().all()]

    def owner_exec(self, sql: str, **params: Any) -> None:
        with self.owner.begin() as conn:
            conn.execute(text(sql), params)

    def owner_fails(self, sql: str, **params: Any) -> str | None:
        """The error text if the owner's statement is refused, else None."""
        try:
            self.owner_exec(sql, **params)
        except Exception as exc:  # noqa: BLE001
            return str(exc)
        return None

    def app_fails(self, org: uuid.UUID, sql: str, **params: Any) -> str | None:
        """Run raw SQL as sovra_app under `org`'s tenant context; the error text or None."""
        try:
            with tenant_scoped_session_for(self.factory, TenantContext(org)) as session:
                session.execute(text(sql), params)
        except Exception as exc:  # noqa: BLE001
            return str(exc)
        return None

    def app_rows(self, org: uuid.UUID | None, sql: str, **params: Any) -> list[dict[str, Any]]:
        session = self.factory()
        try:
            if org is not None:
                session.execute(
                    text("SELECT set_config('app.current_organization_id', :o, true)"),
                    {"o": str(org)},
                )
            return [dict(r) for r in session.execute(text(sql), params).mappings().all()]
        finally:
            session.rollback()
            session.close()

    def active(self, device_uuid: str) -> int:
        return int(
            self.rows(
                f"SELECT count(*) AS n FROM {TABLE} WHERE device_uuid = :d AND state = 'active'",
                d=device_uuid,
            )[0]["n"]
        )


def check_catalog(env: Env) -> None:
    flags = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=TABLE
    )[0]
    check(
        f"{TABLE}: row-level security is ENABLED and FORCED",
        flags["relrowsecurity"] is True and flags["relforcerowsecurity"] is True,
    )
    policies = env.rows(
        "SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = :t", t=TABLE
    )
    check(
        f"{TABLE}: exactly one tenant_isolation policy on organization_id ({policies})",
        len(policies) == 1
        and policies[0]["policyname"] == "tenant_isolation"
        and policies[0]["cmd"] == "ALL"
        and "organization_id" in policies[0]["qual"]
        and "app.current_organization_id" in policies[0]["qual"]
        and "organization_id" in policies[0]["with_check"],
    )
    for privilege, expected in (
        ("SELECT", True),
        # FTF-0802-F1 (0058): INSERT is granted column by column, never on fencing_epoch
        ("INSERT", False),
        ("UPDATE", False),
        ("DELETE", False),
        ("TRUNCATE", False),
    ):
        got = env.rows(
            "SELECT has_table_privilege('sovra_app', :t, :p) AS ok", t=TABLE, p=privilege
        )[0]["ok"]
        check(f"{TABLE}: sovra_app table-level {privilege} is {expected}", got is expected)
    for column, expected in (
        ("state", True),
        ("released_at", True),
        ("holder_ref", False),
        ("organization_id", False),
        ("fencing_epoch", False),
        ("device_uuid", False),
        ("acquired_at", False),
        ("min_vram_bytes", False),
    ):
        got = env.rows(
            "SELECT has_column_privilege('sovra_app', :t, :c, 'UPDATE') AS ok", t=TABLE, c=column
        )[0]["ok"]
        check(f"{TABLE}.{column}: sovra_app column UPDATE is {expected}", got is expected)
    insertable = {
        r["column_name"]: r["ok"]
        for r in env.rows(
            "SELECT column_name, has_column_privilege('sovra_app', :t, column_name, 'INSERT') AS ok "
            "FROM information_schema.columns WHERE table_name = :t",
            t=TABLE,
        )
    }
    check(
        f"{TABLE}: sovra_app may INSERT every column but fencing_epoch ({insertable})",
        insertable.get("fencing_epoch") is False
        and len(insertable) > 1
        and all(ok is True for col, ok in insertable.items() if col != "fencing_epoch"),
    )
    err = env.app_fails(
        uuid.uuid4(),
        f"INSERT INTO {TABLE} (organization_id, provider, device_uuid, device_index, device_name, device_memory_total_bytes, holder_ref, min_vram_bytes, fencing_epoch, state, created_by) "
        "VALUES (current_setting('app.current_organization_id')::uuid, 'local_nvidia', 'GPU-epoch', 0, 'x', 100, 'h', 1, 1, 'active', 'x')",
    )
    check(
        f"{TABLE}: an INSERT naming a fencing epoch is a permission error ({(err or '')[:70]})",
        err is not None and "permission denied" in err,
    )
    seq = env.rows(
        "SELECT has_sequence_privilege('sovra_app', 'compute_device_lease_epoch_seq', 'USAGE') AS ok"
    )[0]["ok"]
    check("sovra_app may draw fencing epochs (sequence USAGE)", seq is True)
    check(
        "the active-device unique index is partial on state = 'active'",
        any(
            "uq_compute_device_leases_active_device" in r["indexdef"]
            and "'active'" in r["indexdef"]
            for r in env.rows("SELECT indexdef FROM pg_indexes WHERE tablename = :t", t=TABLE)
        ),
    )


def candidates(*specs: tuple[int, str, int, int]) -> tuple[store.DeviceCandidate, ...]:
    return tuple(
        store.DeviceCandidate(
            index=i, name=f"NVIDIA TEST-{i}", uuid=u, memory_total_bytes=t, memory_free_bytes=f
        )
        for i, u, t, f in specs
    )


def host_for(work: str) -> t5.Host:
    host = t5.Host()
    host.work_dirs = {work}
    return host


def main() -> None:
    migration_url = _required_env("SOVRA_DATABASE_URL")
    app_password = _required_env("SOVRA_APP_DB_PASSWORD")
    # Downgrade by name, not "-1": later migrations sit on top of 0044, and the round trip must
    # still drop and restore the lease table (FTF-0603-F1 precedent).
    for args in (
        ["upgrade", "head"],
        ["downgrade", "0043_review_queues"],
        ["upgrade", "head"],
    ):
        done = _alembic(args, migration_url)
        check(
            f"alembic {' '.join(args)} runs cleanly\n{done.stdout}\n{done.stderr}",
            done.returncode == 0,
        )
    heads = _alembic(["heads"], migration_url)
    head = heads.stdout.split()
    check(
        f"exactly one head ({heads.stdout.strip()})",
        len(head) == 2 and head[1] == "(head)",
    )
    # 0044 must be on the single head's chain (later migrations may follow it; the head itself is
    # no longer pinned to 0044 once a later migration lands -- 0045 did on 2026-12-01).
    chain = _alembic(
        ["history", "-r", f"0044_compute_device_leases:{head[0] if head else 'heads'}"],
        migration_url,
    )
    check(
        f"0044 is on the head's chain\n{chain.stdout}\n{chain.stderr}",
        chain.returncode == 0 and "-> 0044_compute_device_leases," in chain.stdout,
    )
    if FAILURES:
        _finish()

    owner = create_engine(migration_url)
    app_url = _app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url, pool_size=16, max_overflow=16)
    check("the app engine is the restricted sovra_app role", app_engine.url.username == "sovra_app")
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    env = Env(owner, factory)
    check_catalog(env)

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme P2 {suffix}", slug=f"acme-p2-{suffix}"),
            Organization(name=f"Globex P2 {suffix}", slug=f"globex-p2-{suffix}"),
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id

    tmp = Path(os.path.realpath(os.environ.get("RUNNER_TEMP") or "/tmp")) / f"p2-{suffix}"
    root = tmp / "approved"
    work = root / "work"
    work.mkdir(parents=True)
    real_work = os.path.realpath(work)

    def facts_for(org: uuid.UUID) -> SqlTrainerFacts:
        # the REAL trainer store (0058) as sovra_app: recorded trainers and the database clock
        return SqlTrainerFacts(
            factory, org, settings=HeartbeatSettings(), request_id=f"facts-{uuid.uuid4()}"
        )

    def provider_for(
        org: uuid.UUID,
        request_id: str,
        *,
        host: Any = None,
        facts: Any = "real",
        kill: Any = None,
    ) -> lp.LocalNvidiaProvider:
        # nvidia-smi is simulated (CLAUDE.md "GPU evidence until release"): the device is listed
        # on this host and idle unless a test says otherwise; killing a trainer is simulated too.
        if host is None:
            host = TermHost(base=host_for(real_work))
            host.apps = t5.nv.CommandResult(0, "", "")
        return lp.LocalNvidiaProvider(
            approved_paths=lp.ApprovedLocalPaths((str(root),)),
            work_dir=str(work),
            min_free_storage_bytes=10 * GIB,
            object_store=t5.Store(),
            host=host,
            lease_store=SqlLeaseStore(factory, org, request_id=request_id),
            termination_facts=facts_for(org) if facts == "real" else facts,
            kill_and_verify=kill if kill is not None else FakeKill(),
        )

    def trainer(n: int) -> TrainerIdentity:
        return TrainerIdentity(
            "ab" * 32, "0b0b0b0b-1c1c-4d2d-8e3e-4f4f4f4f4f4f", 4000 + n, 4000 + n, 77 + n
        )

    def record(org: uuid.UUID, lease: Any, n: int = 1) -> TrainerIdentity:
        ident = trainer(n)
        facts_for(org).recorder(
            uuid.UUID(lease.lease_id),
            holder_ref=lease.holder_ref,
            fencing_epoch=lease.fencing_epoch,
        )(ident)
        return ident

    def release_audits(lease_id: str) -> int:
        return int(
            env.rows(
                "SELECT count(*) AS n FROM audit_events WHERE action = 'compute_device_lease.release' AND resource_id = :r",
                r=lease_id,
            )[0]["n"]
        )

    def stop(p: lp.LocalNvidiaProvider, lease: Any) -> Any:
        return asyncio.run(
            p.terminate(
                lease.lease_id, holder_ref=lease.holder_ref, fencing_epoch=lease.fencing_epoch
            )
        )

    pa, pb = provider_for(org_a, "req-a"), provider_for(org_b, "req-b")
    request = lp.ComputeRequest(holder_ref="job-1", min_vram_bytes=10 * GIB)
    a100 = "GPU-5f1c2d3e-aaaa-bbbb-cccc-0123456789ab"  # the recorded host's single qualified device

    # ---- end to end through the real provider ---------------------------------------------------
    import asyncio

    first = asyncio.run(pa.provision(request))
    check(f"A provisions the device (got {first})", isinstance(first, lp.ComputeLease))
    assert isinstance(first, lp.ComputeLease)
    check(
        "the lease is on the probed device and active",
        first.device_uuid == a100 and first.state == "active",
    )
    check("a fresh lease is not a replay", first.replayed is False)
    row = env.rows(f"SELECT * FROM {TABLE} WHERE id = :i", i=first.lease_id)[0]
    check(
        "the stored row is A's, active, with the epoch and holder returned",
        row["organization_id"] == org_a
        and row["state"] == "active"
        and row["released_at"] is None
        and row["fencing_epoch"] == first.fencing_epoch
        and row["holder_ref"] == "job-1"
        and row["created_by"] == "training-worker"
        and row["device_memory_total_bytes"] == first.device_memory_total_bytes,
    )
    audit = env.rows(
        "SELECT details_json AS details, actor_id FROM audit_events WHERE organization_id = :o AND action = 'compute_device_lease.acquire' AND resource_id = :r",
        o=org_a,
        r=first.lease_id,
    )
    check(
        f"one content-free acquire audit row in the same transaction ({audit})",
        len(audit) == 1
        and set(audit[0]["details"]) == {"provider", "device_index", "fencing_epoch"}
        and audit[0]["actor_id"] == "training-worker",
    )

    again = asyncio.run(pa.provision(request))
    check(
        "the same holder asking again replays the same lease",
        isinstance(again, lp.ComputeLease)
        and again.replayed is True
        and again.lease_id == first.lease_id
        and again.fencing_epoch == first.fencing_epoch,
    )
    check("replay wrote no second row", env.active(a100) == 1)
    conflict = asyncio.run(pa.provision(lp.ComputeRequest("job-1", 20 * GIB)))
    check(
        f"the same holder with a different request is holder_conflict (got {conflict})",
        isinstance(conflict, lp.LeaseRefused) and conflict.code == "holder_conflict",
    )

    # another organization: the unique index holds across tenants, RLS hides the row
    busy = asyncio.run(pb.provision(lp.ComputeRequest("job-1", 10 * GIB)))
    check(
        f"B asking for the single leased device is device_busy (got {busy})",
        isinstance(busy, lp.LeaseRefused) and busy.code == "device_busy",
    )
    seen_by_b = asyncio.run(pb.get_status(first.lease_id))
    check(
        f"B cannot read A's lease (same answer as an unknown id): {seen_by_b}",
        isinstance(seen_by_b, lp.LeaseRefused) and seen_by_b.code == "lease_not_found",
    )
    unknown = asyncio.run(pb.get_status(str(uuid.uuid4())))
    check(
        "A's id and a random id are indistinguishable to B",
        isinstance(unknown, lp.LeaseRefused) and unknown.to_dict() == seen_by_b.to_dict(),
    )
    killed_by_b = stop(pb, first)
    check(
        f"B cannot terminate A's lease: {killed_by_b}",
        isinstance(killed_by_b, lp.LeaseRefused) and killed_by_b.code == "lease_not_found",
    )
    check("and A's lease is still active", env.active(a100) == 1)
    status = asyncio.run(pa.get_status(first.lease_id))
    check(
        "A reads its own lease",
        isinstance(status, lp.ComputeStatus)
        and status.state == "active"
        and status.fencing_epoch == first.fencing_epoch
        and status.released_at is None,
    )

    # FTF-0802-F1: holder / epoch binding, then kill-and-verify before any release
    for label, holder, epoch, code in (
        ("another holder", "job-2", first.fencing_epoch, "lease_holder_mismatch"),
        ("a stale epoch", "job-1", first.fencing_epoch - 1, "stale_epoch"),
        ("a newer epoch", "job-1", first.fencing_epoch + 1, "stale_epoch"),
    ):
        if epoch < 1:
            continue
        got = asyncio.run(pa.terminate(first.lease_id, holder_ref=holder, fencing_epoch=epoch))
        check(
            f"A's terminate by {label} is REFUSED {code} (got {got})",
            isinstance(got, lp.LeaseRefused) and got.code == code,
        )
    check(
        "no refused terminate released anything",
        env.active(a100) == 1 and release_audits(first.lease_id) == 0,
    )

    def expect_blocked(label: str, got: Any, code: str) -> None:
        check(
            f"{label}: BLOCKED {code} (got {got})",
            isinstance(got, lp.TerminationBlocked) and got.code == code,
        )
        check(
            f"{label}: the lease stays active and no release was audited",
            env.active(a100) == 1 and release_audits(first.lease_id) == 0,
        )

    expect_blocked(
        "no trainer store",
        stop(provider_for(org_a, "req-a", facts=None), first),
        "trainer_store_not_configured",
    )
    # a fresh lease with no recorded trainer is not past expiry + grace by the database clock
    expect_blocked("no trainer, fresh lease", stop(pa, first), "lease_not_expired")

    def broken_factory() -> Any:
        raise RuntimeError("database unreachable")

    expect_blocked(
        "unreadable trainer store",
        stop(
            provider_for(
                org_a,
                "req-a",
                facts=SqlTrainerFacts(
                    broken_factory, org_a, settings=HeartbeatSettings(), request_id="x"
                ),
            ),
            first,
        ),
        "trainer_store_unavailable",
    )
    # the supervisor's real record (0058) of the trainer group running under the lease
    recorded = record(org_a, first)
    got_trainers = facts_for(org_a).trainers(uuid.UUID(first.lease_id))
    check(f"the recorded trainer reads back ({got_trainers})", got_trainers == [recorded])
    check(
        "B's trainer store sees no trainer for A's lease (RLS)",
        facts_for(org_b).trainers(uuid.UUID(first.lease_id)) == [],
    )
    alive = FakeKill()
    alive.verdicts = {recorded.pgid: "alive"}
    expect_blocked(
        "the trainer survives the kill",
        stop(provider_for(org_a, "req-a", kill=alive), first),
        "trainer_unverified",
    )
    check("the recorded identity was the one killed", alive.killed == [recorded])
    elsewhere = FakeKill()
    elsewhere.verdicts = {recorded.pgid: "another_host"}
    expect_blocked(
        "the trainer runs on another host",
        stop(provider_for(org_a, "req-a", kill=elsewhere), first),
        "lease_on_another_host",
    )
    not_here = TermHost(base=host_for(real_work))
    not_here.gpus = t5.nv.CommandResult(0, "GPU-6a2b3c4d-dddd-eeee-ffff-0123456789ab\n", "")
    expect_blocked(
        "this host's nvidia-smi does not list the device",
        stop(provider_for(org_a, "req-a", host=not_here), first),
        "lease_on_another_host",
    )
    unreadable = TermHost(base=host_for(real_work))
    unreadable.gpus = t5.nv.CommandResult(None, "", "nvidia-smi not found")
    expect_blocked(
        "nvidia-smi unreadable",
        stop(provider_for(org_a, "req-a", host=unreadable), first),
        "gpu_probe_unreadable",
    )
    busy_host = TermHost(base=host_for(real_work))
    busy_host.apps = t5.nv.CommandResult(0, f"{a100}, 31337\n", "")
    busy_kill = FakeKill()
    expect_blocked(
        "a compute process remains on the device",
        stop(provider_for(org_a, "req-a", host=busy_host, kill=busy_kill), first),
        "device_still_in_use",
    )
    check(
        "the trainer was killed and verified before the device check",
        busy_kill.killed == [recorded],
    )

    verified_kill = FakeKill()
    done = stop(provider_for(org_a, "req-a", kill=verified_kill), first)
    check(
        "the release came after the recorded trainer was verified gone",
        verified_kill.killed == [recorded],
    )
    check(
        f"A terminates once (got {done})",
        isinstance(done, lp.TerminationResult)
        and done.already_released is False
        and done.state == "released",
    )
    assert isinstance(done, lp.TerminationResult)
    row = env.rows(f"SELECT state, released_at FROM {TABLE} WHERE id = :i", i=first.lease_id)[0]
    check(
        "the stored row is released with the returned time",
        row["state"] == "released"
        and row["released_at"] is not None
        and row["released_at"].isoformat() == done.released_at,
    )
    check("the device carries no active lease now", env.active(a100) == 0)
    replay_kill = FakeKill()
    replayed_stop = stop(provider_for(org_a, "req-a", kill=replay_kill), first)
    check("a replay kills nothing", replay_kill.killed == [])
    check(
        "a second terminate replays with the SAME release time",
        isinstance(replayed_stop, lp.TerminationResult)
        and replayed_stop.already_released is True
        and replayed_stop.released_at == done.released_at,
    )
    after = asyncio.run(pa.get_status(first.lease_id))
    check(
        "status reads released",
        isinstance(after, lp.ComputeStatus)
        and after.state == "released"
        and after.released_at == done.released_at,
    )
    released_audit = env.rows(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = :o AND action = 'compute_device_lease.release' AND resource_id = :r",
        o=org_a,
        r=first.lease_id,
    )[0]["n"]
    check("exactly one release audit row (the replay wrote none)", released_audit == 1)

    # the freed device goes to B with a strictly larger fencing epoch
    second = asyncio.run(pb.provision(lp.ComputeRequest("job-1", 10 * GIB)))
    check(
        f"B gets the freed device (got {second})",
        isinstance(second, lp.ComputeLease) and second.device_uuid == a100,
    )
    assert isinstance(second, lp.ComputeLease)
    check(
        f"its fencing epoch is strictly larger ({second.fencing_epoch} > {first.fencing_epoch})",
        second.fencing_epoch > first.fencing_epoch,
    )
    check(
        "B's lease is B's",
        env.rows(f"SELECT organization_id FROM {TABLE} WHERE id = :i", i=second.lease_id)[0][
            "organization_id"
        ]
        == org_b,
    )
    check(
        "A's old lease cannot be reactivated through A's provider",
        stop(pa, first).already_released is True,
    )
    check(
        "A's old lease, at its old epoch, cannot stop B's new lease on the device",
        isinstance(
            asyncio.run(
                pb.terminate(second.lease_id, holder_ref="job-1", fencing_epoch=first.fencing_epoch)
            ),
            lp.LeaseRefused,
        )
        and env.active(a100) == 1,
    )
    record(org_b, second)
    check(
        "B stops its lease once its trainer is verified gone",
        isinstance(stop(pb, second), lp.TerminationResult),
    )

    # a holder that released may lease again: a new lease, a new epoch
    third = asyncio.run(pa.provision(request))
    check(
        "the same holder after release gets a NEW lease with a larger epoch",
        isinstance(third, lp.ComputeLease)
        and third.lease_id != first.lease_id
        and not third.replayed
        and third.fencing_epoch > second.fencing_epoch,
    )
    assert isinstance(third, lp.ComputeLease)
    check(
        "a recorded trainer of an OLD lease does not count for the new one (lease_not_expired)",
        getattr(stop(pa, third), "code", None) == "lease_not_expired",
    )
    record(org_a, third)
    check("the third lease is stopped", isinstance(stop(pa, third), lp.TerminationResult))

    # ---- store level: two devices, index order, skip the busy one --------------------------------
    two = candidates(
        (0, "GPU-aaaa-0001", 80 * GIB, 79 * GIB), (1, "GPU-aaaa-0002", 80 * GIB, 79 * GIB)
    )
    ctx_a, ctx_b = TenantContext(org_a), TenantContext(org_b)

    def acquire(ctx: TenantContext, holder: str, vram: int, cands: Any) -> Any:
        try:
            with tenant_scoped_session_for(factory, ctx) as session:
                got = store.acquire_device_lease(
                    session, ctx, ACTOR, holder_ref=holder, min_vram_bytes=vram, candidates=cands
                )
                return (got.lease.device_index, got.replayed, got.lease.id, got.lease.fencing_epoch)
        except store.DeviceLeaseError as exc:
            return exc.code

    r1 = acquire(ctx_a, "multi-1", 10 * GIB, two)
    r2 = acquire(ctx_b, "multi-2", 10 * GIB, two)
    r3 = acquire(ctx_a, "multi-3", 10 * GIB, two)
    check(
        f"first holder gets device 0, a second organization the next device ({r1[:2]}, {r2[:2]})",
        r1[0] == 0 and r2[0] == 1,
    )
    check(f"a third holder finds both devices busy ({r3})", r3 == "device_busy")
    check(
        "a request nothing can satisfy is no_device_with_capacity (not busy)",
        acquire(ctx_a, "multi-4", 200 * GIB, two) == "no_device_with_capacity",
    )
    check(
        "a device with too little FREE VRAM is skipped",
        acquire(ctx_a, "multi-5", 10 * GIB, candidates((0, "GPU-aaaa-0009", 80 * GIB, 1 * GIB)))
        == "no_device_with_capacity",
    )
    for bad in (
        dict(holder="", vram=GIB, cands=two),
        dict(holder="h" * 129, vram=GIB, cands=two),
        dict(holder="x y", vram=GIB, cands=two),
        dict(holder="ok", vram=0, cands=two),
        dict(holder="ok", vram=True, cands=two),
        dict(holder="ok", vram=GIB, cands=()),
        dict(holder="ok", vram=GIB, cands=two + two),
    ):
        got = acquire(ctx_a, bad["holder"], bad["vram"], bad["cands"])
        check(
            f"malformed store request {bad['holder'][:6]!r}/{bad['vram']!r} is invalid_request ({got})",
            got == "invalid_request",
        )
    check(
        "no malformed request wrote a row",
        env.rows(f"SELECT count(*) AS n FROM {TABLE} WHERE holder_ref IN ('', 'x y', 'ok')")[0]["n"]
        == 0,
    )
    # release them
    for ctx, res, holder in ((ctx_a, r1, "multi-1"), (ctx_b, r2, "multi-2")):
        with tenant_scoped_session_for(factory, ctx) as session:
            store.release_device_lease(
                session, ctx, ACTOR, res[2], holder_ref=holder, fencing_epoch=res[3]
            )
    check(
        "both multi-device leases released",
        env.active("GPU-aaaa-0001") == 0 and env.active("GPU-aaaa-0002") == 0,
    )

    # ---- real concurrency -------------------------------------------------------------------------
    one = candidates((0, "GPU-race-0001", 80 * GIB, 79 * GIB))

    def race(jobs: list[tuple[TenantContext, str]]) -> list[Any]:
        results: list[Any] = [None] * len(jobs)
        barrier = threading.Barrier(len(jobs))

        def work(i: int) -> None:
            barrier.wait()
            results[i] = acquire(jobs[i][0], jobs[i][1], 10 * GIB, one)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(len(jobs))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    distinct = race([(ctx_a if i % 2 == 0 else ctx_b, f"race-{i}") for i in range(8)])
    winners = [r for r in distinct if isinstance(r, tuple)]
    check(
        f"8 distinct holders, one device: exactly one lease ({distinct})",
        len(winners) == 1
        and sorted(r for r in distinct if isinstance(r, str)) == ["device_busy"] * 7,
    )
    check("the database holds exactly one active lease on it", env.active("GPU-race-0001") == 1)
    winner_row = env.rows(
        f"SELECT organization_id, holder_ref FROM {TABLE} WHERE id = :i", i=winners[0][2]
    )[0]
    winner_org = winner_row["organization_id"]
    with tenant_scoped_session_for(factory, TenantContext(winner_org)) as session:
        store.release_device_lease(
            session,
            TenantContext(winner_org),
            ACTOR,
            winners[0][2],
            holder_ref=winner_row["holder_ref"],
            fencing_epoch=winners[0][3],
        )
    check("race winner released", env.active("GPU-race-0001") == 0)

    same = race([(ctx_a, "race-same")] * 8)
    leases = {r[2] for r in same if isinstance(r, tuple)}
    check(
        f"one holder x 8 concurrent calls: all succeed with ONE lease ({same})",
        all(isinstance(r, tuple) for r in same) and len(leases) == 1,
    )
    check(
        "exactly one of them was the creator, the rest replays",
        sum(1 for r in same if isinstance(r, tuple) and not r[1]) == 1,
    )
    check(
        "exactly one active row for the holder",
        int(
            env.rows(
                f"SELECT count(*) AS n FROM {TABLE} WHERE holder_ref = 'race-same' AND state = 'active'"
            )[0]["n"]
        )
        == 1,
    )
    same_epoch = next(r[3] for r in same if isinstance(r, tuple))
    with tenant_scoped_session_for(factory, ctx_a) as session:
        store.release_device_lease(
            session,
            ctx_a,
            ACTOR,
            next(iter(leases)),
            holder_ref="race-same",
            fencing_epoch=same_epoch,
        )
    stops: list[Any] = [None] * 6
    with tenant_scoped_session_for(factory, ctx_a) as session:
        victim_lease = store.acquire_device_lease(
            session, ctx_a, ACTOR, holder_ref="race-stop", min_vram_bytes=GIB, candidates=one
        ).lease
        victim, victim_epoch = victim_lease.id, victim_lease.fencing_epoch
    barrier = threading.Barrier(6)

    def release_race(i: int) -> None:
        barrier.wait()
        with tenant_scoped_session_for(factory, ctx_a) as session:
            got = store.release_device_lease(
                session, ctx_a, ACTOR, victim, holder_ref="race-stop", fencing_epoch=victim_epoch
            )
            stops[i] = (got.already_released, got.lease.released_at)

    threads = [threading.Thread(target=release_race, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        f"6 concurrent terminates: one release, five replays, ONE release time ({stops})",
        sum(1 for s in stops if s and not s[0]) == 1 and len({s[1] for s in stops if s}) == 1,
    )
    check(
        "one release audit row for it",
        env.rows(
            "SELECT count(*) AS n FROM audit_events WHERE resource_id = :r AND action = 'compute_device_lease.release'",
            r=str(victim),
        )[0]["n"]
        == 1,
    )

    # ---- FTF-0802-F1: a store release is bound to the holder AND the fencing epoch --------------
    with tenant_scoped_session_for(factory, ctx_a) as session:
        bound = store.acquire_device_lease(
            session,
            ctx_a,
            ACTOR,
            holder_ref="bind-1",
            min_vram_bytes=GIB,
            candidates=candidates((0, "GPU-bind-0001", 80 * GIB, 79 * GIB)),
        ).lease
        bound_id, bound_epoch = bound.id, bound.fencing_epoch

    def bound_row() -> dict[str, Any]:
        return env.rows(
            f"SELECT state, released_at, holder_ref, fencing_epoch FROM {TABLE} WHERE id = :i",
            i=str(bound_id),
        )[0]

    def release_code(ctx: TenantContext, holder: Any, epoch: Any) -> Any:
        try:
            with tenant_scoped_session_for(factory, ctx) as session:
                got = store.release_device_lease(
                    session, ctx, ACTOR, bound_id, holder_ref=holder, fencing_epoch=epoch
                )
                return ("released", got.already_released)
        except store.DeviceLeaseError as exc:
            return exc.code

    def refusals(label: str) -> None:
        before_row = bound_row()
        before_audits = release_audits(str(bound_id))
        for what, ctx, holder, epoch, code in (
            ("another holder", ctx_a, "bind-2", bound_epoch, "lease_holder_mismatch"),
            (
                "another holder at another epoch",
                ctx_a,
                "bind-2",
                bound_epoch + 1,
                "lease_holder_mismatch",
            ),
            ("a stale epoch", ctx_a, "bind-1", bound_epoch - 1, "stale_epoch"),
            ("a newer epoch", ctx_a, "bind-1", bound_epoch + 1, "stale_epoch"),
            ("an empty holder", ctx_a, "", bound_epoch, "invalid_request"),
            ("a zero epoch", ctx_a, "bind-1", 0, "invalid_request"),
            ("a bool epoch", ctx_a, "bind-1", True, "invalid_request"),
            (
                "another organization, right holder and epoch",
                ctx_b,
                "bind-1",
                bound_epoch,
                "lease_not_found",
            ),
        ):
            got = release_code(ctx, holder, epoch)
            check(f"{label}: store release by {what} is {code} (got {got})", got == code)
        check(
            f"{label}: no refused release changed the row or wrote a release audit",
            bound_row() == before_row and release_audits(str(bound_id)) == before_audits,
        )

    refusals("active lease")
    check("the bound lease is still active", bound_row()["state"] == "active")
    check(
        "the right holder at the right epoch releases it",
        release_code(ctx_a, "bind-1", bound_epoch) == ("released", False)
        and bound_row()["state"] == "released"
        and release_audits(str(bound_id)) == 1,
    )
    refusals("released lease")
    check(
        "and replays at the right holder and epoch",
        release_code(ctx_a, "bind-1", bound_epoch) == ("released", True),
    )

    # ---- tampering -------------------------------------------------------------------------------
    with tenant_scoped_session_for(factory, ctx_a) as session:
        live = store.acquire_device_lease(
            session,
            ctx_a,
            ACTOR,
            holder_ref="tamper-live",
            min_vram_bytes=GIB,
            candidates=candidates((0, "GPU-tamper-0001", 80 * GIB, 79 * GIB)),
        ).lease.id
    with tenant_scoped_session_for(factory, ctx_a) as session:
        dead_lease = store.acquire_device_lease(
            session,
            ctx_a,
            ACTOR,
            holder_ref="tamper-dead",
            min_vram_bytes=GIB,
            candidates=candidates((0, "GPU-tamper-0002", 80 * GIB, 79 * GIB)),
        ).lease
        dead = dead_lease.id
        store.release_device_lease(
            session,
            ctx_a,
            ACTOR,
            dead,
            holder_ref="tamper-dead",
            fencing_epoch=dead_lease.fencing_epoch,
        )

    for column, value in (
        ("holder_ref", "'hijack'"),
        ("device_uuid", "'GPU-other'"),
        ("fencing_epoch", "999999"),
        ("organization_id", f"'{org_b}'"),
        ("min_vram_bytes", "1"),
        ("acquired_at", "now()"),
    ):
        err = env.app_fails(
            org_a, f"UPDATE {TABLE} SET {column} = {value} WHERE id = :i", i=str(live)
        )
        check(
            f"sovra_app UPDATE of {column} is refused ({(err or '')[:60]})",
            err is not None and "permission denied" in err,
        )
    err = env.app_fails(org_a, f"DELETE FROM {TABLE} WHERE id = :i", i=str(live))
    check("sovra_app DELETE is refused", err is not None and "permission denied" in err)
    err = env.app_fails(org_a, f"TRUNCATE {TABLE}")
    check("sovra_app TRUNCATE is refused", err is not None and "permission denied" in err)
    err = env.app_fails(
        org_a, f"UPDATE {TABLE} SET state = 'active', released_at = NULL WHERE id = :i", i=str(dead)
    )
    check(
        f"reactivating a released lease is refused by the trigger ({(err or '')[:80]})",
        err is not None and "compute_device_lease_immutable" in err,
    )
    check(
        "and it is still released",
        env.rows(f"SELECT state FROM {TABLE} WHERE id = :i", i=str(dead))[0]["state"] == "released",
    )
    err = env.app_fails(org_a, f"UPDATE {TABLE} SET released_at = now() WHERE id = :i", i=str(dead))
    check("re-stamping a released lease's release time is refused", err is not None)
    err = env.app_fails(
        org_b,
        f"UPDATE {TABLE} SET state = 'released', released_at = now() WHERE id = :i",
        i=str(live),
    )
    check(
        "B's tenant context cannot release A's lease (0 rows updated, no error)",
        err is None
        and env.rows(f"SELECT state FROM {TABLE} WHERE id = :i", i=str(live))[0]["state"]
        == "active",
    )
    err = env.app_fails(
        org_b,
        f"INSERT INTO {TABLE} (organization_id, provider, device_uuid, device_index, device_name, device_memory_total_bytes, holder_ref, min_vram_bytes, state, created_by) "
        f"VALUES (:o, 'local_nvidia', 'GPU-forged', 0, 'x', 100, 'forged', 1, 'active', 'x')",
        o=str(org_a),
    )
    check(
        f"B cannot insert a lease row for A (RLS WITH CHECK) ({(err or '')[:70]})",
        err is not None and "row-level security" in err,
    )
    check(
        "A sees its rows, B sees none of them, no tenant sees nothing",
        len(env.app_rows(org_a, f"SELECT id FROM {TABLE} WHERE id = :i", i=str(live))) == 1
        and env.app_rows(org_b, f"SELECT id FROM {TABLE} WHERE id = :i", i=str(live)) == []
        and env.app_rows(None, f"SELECT id FROM {TABLE}") == [],
    )
    check(
        "B sees only its own rows in an unfiltered read",
        all(
            r["organization_id"] == org_b
            for r in env.app_rows(org_b, f"SELECT organization_id FROM {TABLE}")
        ),
    )

    err = env.owner_fails(f"UPDATE {TABLE} SET holder_ref = 'hijack' WHERE id = :i", i=str(live))
    check(
        "the owner cannot rewrite an identity column either (trigger)",
        err is not None and "compute_device_lease_immutable" in err,
    )
    err = env.owner_fails(
        f"UPDATE {TABLE} SET state = 'active', released_at = NULL WHERE id = :i", i=str(dead)
    )
    check(
        "the owner cannot reactivate a released lease (trigger)",
        err is not None and "compute_device_lease_immutable" in err,
    )
    err = env.owner_fails(
        f"UPDATE {TABLE} SET fencing_epoch = fencing_epoch + 1 WHERE id = :i", i=str(live)
    )
    check(
        "the owner cannot move a fencing epoch (trigger)",
        err is not None and "compute_device_lease_immutable" in err,
    )
    base = f"INSERT INTO {TABLE} (organization_id, provider, device_uuid, device_index, device_name, device_memory_total_bytes, holder_ref, min_vram_bytes, state, released_at, created_by) VALUES (:o, :p, :d, 0, 'x', 100, :h, 1, :s, {{rel}}, 'x')"
    for tag, kw, rel in (
        (
            "a second active lease on a leased device, from ANOTHER organization",
            dict(o=str(org_b), p="local_nvidia", d="GPU-tamper-0001", h="steal", s="active"),
            "NULL",
        ),
        (
            "a second active lease for the same holder",
            dict(o=str(org_a), p="local_nvidia", d="GPU-fresh-0001", h="tamper-live", s="active"),
            "NULL",
        ),
        (
            "an unknown provider",
            dict(o=str(org_a), p="byoc_kubernetes", d="GPU-fresh-0002", h="p1", s="active"),
            "NULL",
        ),
        (
            "an unknown state",
            dict(o=str(org_a), p="local_nvidia", d="GPU-fresh-0003", h="p2", s="paused"),
            "NULL",
        ),
        (
            "an active lease with a release time",
            dict(o=str(org_a), p="local_nvidia", d="GPU-fresh-0004", h="p3", s="active"),
            "now()",
        ),
        (
            "a released lease without a release time",
            dict(o=str(org_a), p="local_nvidia", d="GPU-fresh-0005", h="p4", s="released"),
            "NULL",
        ),
        (
            "a nonexistent organization",
            dict(o=str(uuid.uuid4()), p="local_nvidia", d="GPU-fresh-0006", h="p5", s="active"),
            "NULL",
        ),
        (
            "an empty holder",
            dict(o=str(org_a), p="local_nvidia", d="GPU-fresh-0007", h="", s="active"),
            "NULL",
        ),
    ):
        check(
            f"the database refuses {tag}", env.owner_fails(base.format(rel=rel), **kw) is not None
        )
    check(
        "a RELEASED lease may share a device with an active one (history is kept)",
        env.owner_fails(
            base.format(rel="now()"),
            o=str(org_b),
            p="local_nvidia",
            d="GPU-tamper-0001",
            h="history",
            s="released",
        )
        is None,
    )
    check(
        "the epoch is unique and the sequence only ever moves forward",
        env.rows(f"SELECT count(*) = count(DISTINCT fencing_epoch) AS ok FROM {TABLE}")[0]["ok"]
        is True,
    )

    # ---- the real worker entry against this database ----------------------------------------------
    def entry(*args: str) -> tuple[int, dict[str, Any] | None, str]:
        run_env = {
            **os.environ,
            "SOVRA_DATABASE_URL": app_url,
            "SOVRA_LOCAL_COMPUTE_APPROVED_ROOTS": str(root),
            "SOVRA_TRAINING_WORK_DIR": str(work),
        }
        done = subprocess.run(
            [sys.executable, "-m", "workers.training", "device-lease", *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            env=run_env,
        )
        try:
            body = json.loads(done.stdout) if done.stdout.strip() else None
        except ValueError:
            body = None
        return done.returncode, body, done.stderr

    code, body, err = entry("status", "--organization-id", str(org_a), "--lease-id", str(live))
    check(
        f"entry status of A's live lease exits 0 with its epoch ({code}, {err[-200:]})",
        code == 0
        and body is not None
        and body["state"] == "active"
        and body["lease_id"] == str(live),
    )
    code, body, _ = entry("status", "--organization-id", str(org_b), "--lease-id", str(live))
    check(
        "entry status of A's lease under B exits 3 lease_not_found",
        code == 3 and body is not None and body["code"] == "lease_not_found",
    )
    live_epoch = int(
        env.rows(f"SELECT fencing_epoch FROM {TABLE} WHERE id = :i", i=str(live))[0][
            "fencing_epoch"
        ]
    )
    code, body, _ = entry("status", "--organization-id", str(org_a), "--lease-id", str(live))
    check(
        "entry status shows the fencing epoch a terminate must name",
        code == 0 and body is not None and body["fencing_epoch"] == live_epoch,
    )
    term = ("terminate", "--organization-id", str(org_a), "--lease-id", str(live))
    for label, extra, want in (
        (
            "another holder",
            ("--holder-ref", "intruder", "--fencing-epoch", str(live_epoch)),
            "lease_holder_mismatch",
        ),
        (
            "a stale epoch",
            ("--holder-ref", "tamper-live", "--fencing-epoch", str(live_epoch + 1)),
            "stale_epoch",
        ),
    ):
        code, body, _ = entry(*term, *extra)
        check(
            f"entry terminate by {label} exits 3 {want} ({code}, {body})",
            code == 3 and body is not None and body["code"] == want,
        )
    for label, extra in (
        ("no --holder-ref", ("--fencing-epoch", str(live_epoch))),
        ("no --fencing-epoch", ("--holder-ref", "tamper-live")),
        ("a zero epoch", ("--holder-ref", "tamper-live", "--fencing-epoch", "0")),
    ):
        code, _, _ = entry(*term, *extra)
        check(f"entry terminate with {label} is a usage error (2)", code == 2)
    gpu_here = (
        subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True).returncode == 0
        if shutil_which("nvidia-smi")
        else False
    )
    if not gpu_here:
        # The real entry, the real trainer store and the REAL nvidia-smi: with no GPU on this
        # machine nothing can be verified, so the lease is never released (no fake GPU).
        code, body, err = entry(
            *term, "--holder-ref", "tamper-live", "--fencing-epoch", str(live_epoch)
        )
        check(
            f"entry terminate on this GPU-less machine exits 3 BLOCKED gpu_probe_unreadable ({code}, {body}, {err[-200:]})",
            code == 3
            and body is not None
            and body["status"] == "BLOCKED"
            and body["code"] == "gpu_probe_unreadable",
        )
    check(
        "no entry terminate released the live lease",
        env.rows(f"SELECT state FROM {TABLE} WHERE id = :i", i=str(live))[0]["state"] == "active"
        and release_audits(str(live)) == 0,
    )
    before = int(env.rows(f"SELECT count(*) AS n FROM {TABLE}")[0]["n"])
    code, body, _ = entry(
        "provision",
        "--organization-id",
        str(org_a),
        "--holder-ref",
        "entry-job",
        "--min-vram-gb",
        "1",
        "--min-free-storage-gb",
        "1",
    )
    if not gpu_here:
        check(
            f"entry provision on this GPU-less machine exits 3 BLOCKED, blocked_external ({code}, {body})",
            code == 3
            and body is not None
            and body["status"] == "BLOCKED"
            and body["blocked_external"] is True,
        )
        check(
            "and wrote no lease row",
            int(env.rows(f"SELECT count(*) AS n FROM {TABLE}")[0]["n"]) == before,
        )
    code, _, _ = entry("status", "--organization-id", str(org_a), "--lease-id", "not-a-uuid")
    check("entry status with a malformed id exits 3 (invalid_request)", code == 3)
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "workers.training",
            "device-lease",
            "status",
            "--organization-id",
            str(org_a),
            "--lease-id",
            str(live),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k != "SOVRA_DATABASE_URL"},
    )
    check("entry with no SOVRA_DATABASE_URL is a usage error (2)", done.returncode == 2)

    _finish()


def shutil_which(name: str) -> str | None:
    import shutil

    return shutil.which(name)


if __name__ == "__main__":
    main()
