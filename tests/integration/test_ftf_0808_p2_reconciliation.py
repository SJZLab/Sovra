#!/usr/bin/env python3
# mypy: disable-error-code="arg-type,attr-defined,return-value,assignment,method-assign,misc,func-returns-value,union-attr,index,no-untyped-def,var-annotated,call-arg"
# ruff: noqa: E501
"""FTF-0808-P2 real proof: the durable termination reconciliation record on a live PostgreSQL 16
(migration 0052_compute_reconciliations) and the real verified-termination CLI over it.

- migrations: upgrade head, downgrade by name to 0051, upgrade head; exactly one head with 0052 on
  its chain;
- catalog (Law 18): row-level security ENABLED + FORCED with one `tenant_isolation` policy;
  sovra_app has SELECT and INSERT, column UPDATE on the mutable columns only, no DELETE/TRUNCATE;
- as sovra_app through `SqlReconciliationStore`: write-ahead insert, fenced updates, the record
  mapped back field for field; another organization reads nothing, cannot update the row and cannot
  insert one for this organization; DELETE is refused; a stale writer is refused;
- the trigger and CHECKs, even as the owner: a generation jump, a rewritten CLEARED record, a
  rewritten identity column (organization, key, project, job, lease, provider, scope) are refused;
  a cleared record with an open charge, a key that is not organization/job/lease, a code outside the
  closed set and a malformed scope digest are refused;
- real concurrency: 8 first writers of one key -> one row; 8 writers at one generation -> one wins;
- the REAL CLI (`python -m workers.training device-lease terminate-verified|reconcile`, app-role
  URL) over the REAL local_nvidia provider and lease store, on a lease acquired from a SIMULATED GPU
  inventory (owner rule 2026-12-02; the real-GPU command is in docs/certifications/gpu-owed.md):
  CLEARED with the lease released, a replayed reconcile, another organization's key answering
  exactly like an unknown key, another holder refused before any write;
- FTF-0802-F1: the local terminate kills and verifies the lease's trainer (a REAL process group
  recorded in compute_lease_trainers) and probes the device free with a SIMULATED nvidia-smi on
  the CLI's PATH before it releases; with no readable nvidia-smi, the device not on this host, or
  a compute process left on it, the CLI is RECONCILIATION_REQUIRED with the charge open and the
  lease still held (the trainer untouched where it was not verified);
- the downgrade is refused while a record exists, and FORCE row-level security is still on after.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0808_p2_reconciliation.py`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
API_ROOT = ROOT / "apps" / "api"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(API_ROOT))


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with redirect_stdout(io.StringIO()):
        spec.loader.exec_module(module)
    return module


p2 = _load("ftf0803p2_real_for_0808", "tests/integration/test_ftf_0803_p2_device_leases.py")

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import process_identity as pi  # noqa: E402
from workers.training import verified_termination as vt  # noqa: E402
from workers.training.device_lease_binding import SqlLeaseStore  # noqa: E402
from workers.training.heartbeat_binding import SqlTrainerFacts  # noqa: E402
from workers.training.reconciliation_binding import (  # noqa: E402
    ScopeMismatchError,
    SqlReconciliationStore,
    scope_digest,
)

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.compute import reconciliation_store as rs  # noqa: E402

CID = "FTF-0808-P2"
REVISION = "0052_compute_reconciliations"
PARENT = "0051_byoc_job_leases"
TABLE = "compute_reconciliation_records"
LOCAL = scope_digest("local_nvidia")
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: bool) -> None:
    CHECKS[0] += 1
    print(f"[{'PASS' if condition else 'FAIL'}] {description}")
    if not condition:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} reconciliation record real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} reconciliation record real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def record(
    org: uuid.UUID, job: str, lease: str, state: str = "TERMINATING", **over: Any
) -> vt.ReconciliationRecord:
    values: dict[str, Any] = {
        "key": f"{org}/{job}/{lease}",
        "organization_id": str(org),
        "project_id": str(uuid.UUID(int=7)),
        "job_id": job,
        "lease_id": lease,
        "provider": "local_nvidia",
        "state": state,
        "attempts": 0 if state == "TERMINATING" else 1,
        "last_code": {"TERMINATING": "intent", "CLEARED": "verified_absent"}.get(
            state, "attempts_exhausted"
        ),
        "pending_charges_open": state != "CLEARED",
        "request_id": "req-live",
    }
    values.update(over)
    return vt.ReconciliationRecord(**values)


def raised(fn: Any) -> BaseException | None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001
        return exc
    return None


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    for args in (["upgrade", "head"], ["downgrade", PARENT], ["upgrade", "head"]):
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
    app_url = p2._app_role_url(migration_url, app_password)
    app_engine = create_engine(app_url, pool_size=16, max_overflow=16)
    factory = sessionmaker(bind=app_engine, expire_on_commit=False)
    env = p2.Env(owner, factory)

    # --- catalog (Law 18) ---
    flags = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=TABLE
    )[0]
    check(
        f"{TABLE}: row-level security ENABLED and FORCED",
        flags["relrowsecurity"] is True and flags["relforcerowsecurity"] is True,
    )
    policies = env.rows(
        "SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = :t", t=TABLE
    )
    check(
        f"{TABLE}: exactly one tenant_isolation policy, USING and WITH CHECK on the organization ({policies})",
        len(policies) == 1
        and policies[0]["policyname"] == "tenant_isolation"
        and policies[0]["cmd"] == "ALL"
        and "app.current_organization_id" in policies[0]["qual"]
        and "app.current_organization_id" in policies[0]["with_check"],
    )
    for privilege, expected in (
        ("SELECT", True),
        ("INSERT", True),
        ("UPDATE", False),
        ("DELETE", False),
        ("TRUNCATE", False),
        ("REFERENCES", False),
        ("TRIGGER", False),
    ):
        got = env.rows(
            "SELECT has_table_privilege('sovra_app', :t, :p) AS ok", t=TABLE, p=privilege
        )[0]["ok"]
        check(f"{TABLE}: sovra_app table-level {privilege} is {expected}", got is expected)
    for column in (
        "state",
        "attempts",
        "last_code",
        "pending_charges_open",
        "request_id",
        "generation",
    ):
        got = env.rows(
            "SELECT has_column_privilege('sovra_app', :t, :c, 'UPDATE') AS ok", t=TABLE, c=column
        )[0]["ok"]
        check(f"{TABLE}.{column}: sovra_app may UPDATE", got is True)
    for column in (
        "id",
        "organization_id",
        "record_key",
        "project_id",
        "job_id",
        "lease_id",
        "provider",
        "scope_digest",
        "created_at",
        "updated_at",
    ):
        got = env.rows(
            "SELECT has_column_privilege('sovra_app', :t, :c, 'UPDATE') AS ok", t=TABLE, c=column
        )[0]["ok"]
        check(f"{TABLE}.{column}: sovra_app may NOT update", got is False)
    trig = env.rows(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) AND NOT tgisinternal",
        t=TABLE,
    )
    check(
        f"the fenced trigger is installed ({trig})",
        [r["tgname"] for r in trig] == ["compute_reconciliation_records_fenced"],
    )

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme 0808 {suffix}", slug=f"acme-0808-{suffix}"),
            Organization(name=f"Globex 0808 {suffix}", slug=f"globex-0808-{suffix}"),
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id

    def store(org: uuid.UUID, scope: str = LOCAL) -> SqlReconciliationStore:
        return SqlReconciliationStore(factory, org, scope=scope, request_id="req-live")

    run = asyncio.run
    job, lease = str(uuid.uuid4()), str(uuid.uuid4())
    key = f"{org_a}/{job}/{lease}"
    a = store(org_a)
    check("an absent key reads None", run(a.read(key)) is None)
    run(a.write(record(org_a, job, lease)))
    run(a.write(record(org_a, job, lease, "RECONCILIATION_REQUIRED", attempts=3)))
    row = env.rows(f"SELECT * FROM {TABLE} WHERE record_key = :k", k=key)
    check(
        "write-ahead insert then a fenced update: generation 2, the charge open, this scope",
        len(row) == 1
        and (
            row[0]["state"],
            row[0]["generation"],
            row[0]["pending_charges_open"],
            row[0]["scope_digest"],
            row[0]["organization_id"],
        )
        == ("RECONCILIATION_REQUIRED", 2, True, LOCAL, org_a)
        and row[0]["updated_at"] >= row[0]["created_at"],
    )
    check(
        "a read maps the stored record field for field",
        run(store(org_a).read(key))
        == record(org_a, job, lease, "RECONCILIATION_REQUIRED", attempts=3),
    )
    check("another organization reads the key as absent (RLS)", run(store(org_b).read(key)) is None)
    check(
        "another organization sees no row at all",
        env.app_rows(org_b, f"SELECT count(*) AS n FROM {TABLE}")[0]["n"] == 0
        and env.app_rows(None, f"SELECT count(*) AS n FROM {TABLE}")[0]["n"] == 0,
    )
    env.app_fails(
        org_b,
        f"UPDATE {TABLE} SET state = 'CLEARED', pending_charges_open = false, last_code = 'verified_absent', generation = generation + 1 WHERE record_key = :k",
        k=key,
    )
    check(
        "another organization's UPDATE changes nothing",
        env.rows(f"SELECT state, generation FROM {TABLE} WHERE record_key = :k", k=key)[0]
        == {"state": "RECONCILIATION_REQUIRED", "generation": 2},
    )
    forged = env.app_fails(
        org_b,
        f"INSERT INTO {TABLE} (organization_id, record_key, project_id, job_id, lease_id, provider, scope_digest, state, attempts, last_code, pending_charges_open, request_id, generation) "
        "VALUES (:o, :k, 'p', 'j', 'l', 'local_nvidia', :d, 'CLEARED', 0, 'verified_absent', false, 'r', 1)",
        o=str(org_a),
        k=f"{org_a}/j/l",
        d=LOCAL,
    )
    check(
        f"another organization cannot insert a record for this one (WITH CHECK) ({str(forged)[:80]})",
        forged is not None and "row-level security" in forged,
    )
    deleted = env.app_fails(org_a, f"DELETE FROM {TABLE} WHERE record_key = :k", k=key)
    check(
        f"sovra_app cannot DELETE a record ({str(deleted)[:60]})",
        deleted is not None and "permission denied" in deleted,
    )
    stale = store(org_a)
    run(stale.read(key))
    run(a.write(record(org_a, job, lease)))
    err = raised(lambda: run(stale.write(record(org_a, job, lease, "CLEARED"))))
    check(
        f"a stale writer is refused ({err!r})",
        isinstance(err, rs.ReconciliationRecordError) and err.code == "record_conflict",
    )
    check(
        "...and the stored record is the newer one",
        env.rows(f"SELECT state, generation FROM {TABLE} WHERE record_key = :k", k=key)[0]
        == {"state": "TERMINATING", "generation": 3},
    )
    other_scope = store(org_a, scope_digest("byoc_kubernetes", "kind-x", "ns"))
    check(
        "a store of another scope reads reconciliation_scope_mismatch",
        isinstance(raised(lambda: run(other_scope.read(key))), ScopeMismatchError),
    )

    # --- the trigger and the CHECKs ---
    for name, sql in {
        "a generation jump": "UPDATE {t} SET generation = generation + 2 WHERE record_key = :k",
        "an unchanged generation": "UPDATE {t} SET attempts = 1 WHERE record_key = :k",
        "a rewritten organization": f"UPDATE {{t}} SET organization_id = '{org_b}', generation = generation + 1 WHERE record_key = :k",
        "a rewritten key": "UPDATE {t} SET record_key = record_key || 'x', generation = generation + 1 WHERE record_key = :k",
        "a rewritten project": "UPDATE {t} SET project_id = 'other', generation = generation + 1 WHERE record_key = :k",
        "a rewritten job": "UPDATE {t} SET job_id = 'other', generation = generation + 1 WHERE record_key = :k",
        "a rewritten lease": "UPDATE {t} SET lease_id = 'other', generation = generation + 1 WHERE record_key = :k",
        "a rewritten provider": "UPDATE {t} SET provider = 'byoc_kubernetes', generation = generation + 1 WHERE record_key = :k",
        "a rewritten scope": "UPDATE {t} SET scope_digest = repeat('0', 64), generation = generation + 1 WHERE record_key = :k",
        "a rewritten creation time": "UPDATE {t} SET created_at = now() - interval '1 day', generation = generation + 1 WHERE record_key = :k",
    }.items():
        msg = env.owner_fails(sql.format(t=TABLE), k=key)
        check(
            f"the trigger refuses {name}, even as the owner",
            msg is not None and "compute_reconciliation_record_fenced" in msg,
        )
    ok = env.owner_fails(
        f"UPDATE {TABLE} SET attempts = 1, generation = generation + 1 WHERE record_key = :k", k=key
    )
    check(f"exactly the next generation is accepted ({ok})", ok is None)
    run(store(org_a).read(key))
    cleared = store(org_a)
    run(cleared.read(key))
    run(cleared.write(record(org_a, job, lease, "CLEARED")))
    final = env.owner_fails(
        f"UPDATE {TABLE} SET state = 'TERMINATING', pending_charges_open = true, last_code = 'intent', generation = generation + 1 WHERE record_key = :k",
        k=key,
    )
    check(
        "a CLEARED record is final, even for the owner",
        final is not None and "compute_reconciliation_record_fenced" in final,
    )
    insert = (
        f"INSERT INTO {TABLE} (organization_id, record_key, project_id, job_id, lease_id, provider, scope_digest, state, attempts, last_code, pending_charges_open, request_id, generation) "
        "VALUES (:o, :k, 'p', 'j', 'l', :prov, :d, :s, :n, :c, :open, 'r', :g)"
    )
    good = {
        "o": str(org_a),
        "k": f"{org_a}/j/l",
        "prov": "local_nvidia",
        "d": LOCAL,
        "s": "TERMINATING",
        "n": 0,
        "c": "intent",
        "open": True,
        "g": 1,
    }
    for name, over, constraint in (
        (
            "a cleared record with an open charge",
            {"s": "CLEARED", "c": "verified_absent"},
            "ck_compute_reconciliation_records_charge",
        ),
        (
            "an unresolved record without a charge",
            {"s": "RECONCILIATION_REQUIRED", "open": False, "c": "attempts_exhausted"},
            "ck_compute_reconciliation_records_charge",
        ),
        (
            "a key that is not organization/job/lease",
            {"k": f"{org_b}/j/l"},
            "ck_compute_reconciliation_records_key",
        ),
        (
            "a code outside the closed set",
            {"c": "Job stuck in namespace x"},
            "ck_compute_reconciliation_records_code",
        ),
        ("a malformed scope digest", {"d": "XYZ"}, "ck_compute_reconciliation_records_scope"),
        ("an unknown provider", {"prov": "aws"}, "ck_compute_reconciliation_records_provider"),
        ("an unknown state", {"s": "DONE"}, "ck_compute_reconciliation_records_state"),
        ("six attempts", {"n": 6}, "ck_compute_reconciliation_records_numbers"),
        ("generation zero", {"g": 0}, "ck_compute_reconciliation_records_numbers"),
    ):
        msg = env.owner_fails(insert, **{**good, **over})
        check(f"the database refuses {name} ({constraint})", msg is not None and constraint in msg)

    # --- real concurrency ---
    def race(n: int, body: Any) -> list[BaseException | None]:
        barrier = threading.Barrier(n)
        results: list[BaseException | None] = [None] * n

        def worker(i: int) -> None:
            try:
                barrier.wait()
                body(i)
            except BaseException as exc:  # noqa: BLE001
                results[i] = exc

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    job2, lease2 = str(uuid.uuid4()), str(uuid.uuid4())
    key2 = f"{org_a}/{job2}/{lease2}"
    firsts = [store(org_a) for _ in range(8)]
    for s in firsts:
        run(s.read(key2))
    outcomes = race(8, lambda i: run(firsts[i].write(record(org_a, job2, lease2))))
    check(
        f"8 concurrent first writers of one key: exactly one row ({[type(o).__name__ for o in outcomes]})",
        outcomes.count(None) == 1
        and all(
            isinstance(o, rs.ReconciliationRecordError) and o.code == "record_conflict"
            for o in outcomes
            if o is not None
        )
        and env.rows(f"SELECT count(*) AS n FROM {TABLE} WHERE record_key = :k", k=key2)[0]["n"]
        == 1,
    )
    writers = [store(org_a) for _ in range(8)]
    for s in writers:
        run(s.read(key2))
    outcomes = race(
        8,
        lambda i: run(
            writers[i].write(
                record(org_a, job2, lease2, "RECONCILIATION_REQUIRED", attempts=i % 5 + 1)
            )
        ),
    )
    check(
        f"8 concurrent writers at one generation: exactly one wins ({[type(o).__name__ for o in outcomes]})",
        outcomes.count(None) == 1
        and env.rows(f"SELECT generation FROM {TABLE} WHERE record_key = :k", k=key2)[0][
            "generation"
        ]
        == 2,
    )

    # --- the real CLI over the real provider (simulated GPU inventory) ---
    leases = SqlLeaseStore(factory, org_a, request_id="req-sim")
    device = lp.InventoryDevice(
        0,
        "SIMULATED GPU (FTF-0808-P2)",
        "GPU-sim-0808-" + suffix,
        "535",
        80 << 30,
        79 << 30,
        (8, 0),
        True,
    )
    held, _ = leases.acquire("holder-0808", 10 << 30, (device,))
    epoch = str(held.fencing_epoch)
    project, job3 = str(uuid.uuid4()), str(uuid.uuid4())
    # FTF-0802-F1 (CLAUDE.md "GPU evidence until release"): the CLI's local terminate kills and
    # verifies the lease's trainer, then probes the device free with nvidia-smi, before it
    # releases. nvidia-smi is SIMULATED by a scripted executable put on the CLI's PATH (scenario
    # in SIM_GPUS / SIM_APPS); the trainer facts are the REAL compute_lease_trainers rows (0058)
    # read by the CLI as sovra_app; the trainer is a REAL process group on this host recorded
    # there, and the real kill_group_and_verify kills it. Production never fakes a GPU.
    sim_dir = tempfile.mkdtemp(prefix="sim-nvidia-smi-")
    sim = Path(sim_dir) / "nvidia-smi"
    sim.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  --query-gpu=uuid) printf '%s\\n' \"$SIM_GPUS\" ;;\n"
        "  --query-compute-apps=gpu_uuid,pid) printf '%s\\n' \"$SIM_APPS\" ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n"
    )
    sim.chmod(0o755)
    base_path = os.environ.get("PATH", "")
    cli_env = {**os.environ, "SOVRA_DATABASE_URL": app_url, "PYTHONPATH": str(ROOT)}
    facts = SqlTrainerFacts.from_environment(
        {"SOVRA_DATABASE_URL": app_url}, org_a, request_id="req-trainer-0808"
    )
    record_trainer = facts.recorder(
        uuid.UUID(held.lease_id), holder_ref="holder-0808", fencing_epoch=held.fencing_epoch
    )

    def spawn_trainer() -> tuple[subprocess.Popen[bytes], Any]:
        proc = subprocess.Popen(["sleep", "300"], start_new_session=True)
        identity = None
        for _ in range(200):
            identity = pi.identity_of(proc.pid)
            if identity is not None:
                break
            time.sleep(0.01)
        return proc, identity

    def cli(*argv: str, gpus: str | None = None, apps: str = "") -> tuple[int, dict[str, Any], str]:
        run_env = dict(cli_env)
        if gpus is None:
            run_env["PATH"] = base_path  # no simulated nvidia-smi on this PATH
        else:
            run_env["PATH"] = f"{sim_dir}{os.pathsep}{base_path}"
            run_env["SIM_GPUS"], run_env["SIM_APPS"] = gpus, apps
        done = subprocess.run(
            [sys.executable, "-m", "workers.training", "device-lease", *argv],
            env=run_env,
            capture_output=True,
            text=True,
            cwd=str(ROOT),
        )
        try:
            payload = json.loads(done.stdout)
        except ValueError:
            payload = {}
        return done.returncode, payload, done.stderr

    def lease_state() -> str | None:
        found = env.rows(
            "SELECT state FROM compute_device_leases WHERE id = CAST(:i AS uuid)", i=held.lease_id
        )
        return found[0]["state"] if found else None

    def terminate_args(job_id: str, holder: str = "holder-0808") -> list[str]:
        return [
            "terminate-verified",
            "--organization-id",
            str(org_a),
            "--project-id",
            project,
            "--job-id",
            job_id,
            "--lease-id",
            held.lease_id,
            "--holder-ref",
            holder,
            "--fencing-epoch",
            epoch,
            "--max-attempts",
            "1",
        ]

    mismatch = cli(*terminate_args(job3, holder="someone-else"), gpus=device.uuid)
    check(
        f"CLI: another holder is refused before any write ({mismatch[1].get('code')})",
        mismatch[0] == 3
        and mismatch[1].get("code") == "cleanup_owner_mismatch"
        and env.rows(f"SELECT count(*) AS n FROM {TABLE} WHERE job_id = :j", j=job3)[0]["n"] == 0,
    )
    # FTF-0802-F1 (the decertifying fault: a local terminate-verified cleared while the trainer
    # ran). While the device cannot be verified free, the real CLI is RECONCILIATION_REQUIRED
    # with the charge open and the lease still held -- each case under its own job key.
    trainer, identity = spawn_trainer()
    try:
        check(f"a real trainer group is recorded for the lease ({identity})", identity is not None)
        record_trainer(identity)
        recorded = env.rows(
            "SELECT pgid FROM compute_lease_trainers WHERE lease_id = CAST(:i AS uuid)",
            i=held.lease_id,
        )
        check(
            "...in compute_lease_trainers",
            [r["pgid"] for r in recorded] == [identity.pgid],
        )
        for label, sim_args in (
            ("no readable nvidia-smi on this host", {"gpus": None}),
            ("this host's nvidia-smi does not list the lease's device", {"gpus": "GPU-other"}),
        ):
            job_b = str(uuid.uuid4())
            rc, out, err = cli(*terminate_args(job_b), **sim_args)
            rows_b = env.rows(
                f"SELECT state, pending_charges_open, last_code FROM {TABLE} WHERE job_id = :j",
                j=job_b,
            )
            check(
                f"CLI terminate-verified, {label}: RECONCILIATION_REQUIRED termination_blocked, "
                f"exit 3, the charge open, the lease still active, the trainer still running "
                f"({rc} {out.get('status')} {out.get('code')} {err[-200:]})",
                rc == 3
                and out.get("status") == "RECONCILIATION_REQUIRED"
                and out.get("code") == "termination_blocked"
                and out.get("pending_charges_open") is True
                and rows_b
                == [
                    {
                        "state": "RECONCILIATION_REQUIRED",
                        "pending_charges_open": True,
                        "last_code": "termination_blocked",
                    }
                ]
                and lease_state() == "active"
                and trainer.poll() is None,
            )
        # A compute process still on the device after the trainer is killed: never released.
        job_b = str(uuid.uuid4())
        rc, out, _ = cli(*terminate_args(job_b), gpus=device.uuid, apps=f"{device.uuid}, 4242")
        check(
            f"CLI terminate-verified, a compute process still on the device: "
            f"RECONCILIATION_REQUIRED, the charge open, the lease still active ({rc} {out.get('code')})",
            rc == 3
            and out.get("status") == "RECONCILIATION_REQUIRED"
            and out.get("code") == "termination_blocked"
            and out.get("pending_charges_open") is True
            and lease_state() == "active",
        )
    finally:
        if trainer.poll() is None:
            trainer.kill()
        trainer.wait()
    # A second trainer, running, for the clearing run: kill-and-verify must take it down.
    trainer2, identity2 = spawn_trainer()
    try:
        record_trainer(identity2)
        rc, out, err = cli(*terminate_args(job3), gpus=f"GPU-other\n{device.uuid}", apps="")
        try:
            trainer2.wait(timeout=10)
            trainer2_gone = True
        except subprocess.TimeoutExpired:
            trainer2_gone = False
    finally:
        if trainer2.poll() is None:
            trainer2.kill()
        trainer2.wait()
    check(
        f"CLI terminate-verified on the real lease: CLEARED, exit 0 ({rc} {out.get('code')} {err[-300:]})",
        rc == 0 and out.get("status") == "CLEARED" and out.get("attempts") == 1,
    )
    check(
        "...only after the recorded trainers were killed and verified gone (the running one "
        "was killed by the CLI) and the simulated nvidia-smi showed the device free",
        trainer2_gone and identity2 is not None,
    )
    lease_row = env.rows(
        "SELECT state, released_at FROM compute_device_leases WHERE id = CAST(:i AS uuid)",
        i=held.lease_id,
    )
    check(
        "...the device lease is released in the database",
        lease_row
        and lease_row[0]["state"] == "released"
        and lease_row[0]["released_at"] is not None,
    )
    key3 = f"{org_a}/{job3}/{held.lease_id}"
    stored = env.rows(
        f"SELECT state, generation, pending_charges_open, last_code FROM {TABLE} WHERE record_key = :k",
        k=key3,
    )
    check(
        f"...and the record went TERMINATING -> CLEARED ({stored})",
        stored
        == [
            {
                "state": "CLEARED",
                "generation": 2,
                "pending_charges_open": False,
                "last_code": "verified_absent",
            }
        ],
    )
    rc, out, _ = cli(
        "reconcile",
        "--organization-id",
        str(org_a),
        "--key",
        key3,
        "--holder-ref",
        "holder-0808",
        "--fencing-epoch",
        epoch,
        gpus=device.uuid,
    )
    check(
        "CLI reconcile of the CLEARED key: replay, exit 0, record untouched",
        rc == 0
        and out.get("replayed") is True
        and env.rows(f"SELECT generation FROM {TABLE} WHERE record_key = :k", k=key3)[0][
            "generation"
        ]
        == 2,
    )
    unknown = cli(
        "reconcile",
        "--organization-id",
        str(org_b),
        "--key",
        f"{org_b}/{job3}/{uuid.uuid4()}",
        "--holder-ref",
        "holder-0808",
        "--fencing-epoch",
        epoch,
        gpus=device.uuid,
    )
    foreign = cli(
        "reconcile",
        "--organization-id",
        str(org_b),
        "--key",
        key3,
        "--holder-ref",
        "holder-0808",
        "--fencing-epoch",
        epoch,
        gpus=device.uuid,
    )
    check(
        f"CLI: another organization's key answers exactly like an unknown key ({foreign[1].get('code')})",
        unknown[:2] == foreign[:2]
        and foreign[0] == 3
        and foreign[1].get("code") == "reconciliation_record_not_found",
    )

    shutil.rmtree(sim_dir, ignore_errors=True)

    # --- the downgrade is refused while a record exists ---
    before = p2._alembic(["current"], migration_url).stdout
    down = p2._alembic(["downgrade", PARENT], migration_url)
    check(
        f"a downgrade while records exist is refused\n{down.stderr[-300:]}",
        down.returncode != 0 and "compute_reconciliation_records_not_empty" in down.stderr,
    )
    flags = env.rows("SELECT relforcerowsecurity FROM pg_class WHERE relname = :t", t=TABLE)[0]
    check(
        "...and FORCE row-level security is still on after the refused downgrade",
        flags["relforcerowsecurity"] is True,
    )
    current = p2._alembic(["current"], migration_url).stdout
    check(
        f"...and the database is still where it was ({before.strip()}), on {REVISION}'s chain",
        current == before and bool(before.strip()),
    )
    lease_scope_0054(env, owner, factory, migration_url, org_a, org_b)
    _finish()


def lease_scope_0054(
    env: Any, owner: Any, factory: Any, migration_url: str, org_a: uuid.UUID, org_b: uuid.UUID
) -> None:
    """FTF-0808-P2-F1, migration 0054: the BYOC lease's scope digest on real PostgreSQL."""
    from sqlalchemy import text
    from workers.training.device_lease_binding import SqlJobLeaseStore

    leases = "compute_device_leases"
    chain = p2._alembic(["history", "-r", "0052_compute_reconciliations:heads"], migration_url)
    check(
        f"0054_byoc_lease_scope is on the head's chain above 0052\n{chain.stdout}",
        "-> 0054_byoc_lease_scope" in chain.stdout,
    )
    column = env.rows(
        "SELECT is_nullable, character_maximum_length AS n FROM information_schema.columns "
        "WHERE table_name = :t AND column_name = 'scope_digest'",
        t=leases,
    )
    check(
        f"compute_device_leases.scope_digest: nullable, 64 characters ({column})",
        column == [{"is_nullable": "YES", "n": 64}],
    )
    flags = env.rows("SELECT relforcerowsecurity FROM pg_class WHERE relname = :t", t=leases)[0]
    check("compute_device_leases keeps FORCE row-level security", flags["relforcerowsecurity"])
    right = scope_digest("byoc_kubernetes", "kube-system-uid-a", "sovra-jobs")
    other = scope_digest("byoc_kubernetes", "kube-system-uid-b", "sovra-jobs")
    jobs = SqlJobLeaseStore(factory, org_a, request_id="req-0054")
    res = str(uuid.uuid4())
    row, replayed = jobs.acquire("holder-0054", res, right)
    stored = env.rows(
        f"SELECT scope_digest FROM {leases} WHERE id = CAST(:i AS uuid)", i=row.lease_record_id
    )
    check(
        "as sovra_app: the digest is written in the lease INSERT and read back on the row",
        (row.scope_digest, replayed, stored) == (right, False, [{"scope_digest": right}]),
    )
    again = jobs.acquire("holder-0054", res, right)
    moved = raised(lambda: jobs.acquire("holder-0054", res, other))
    check(
        "the same scope replays; another scope for the same holder is holder_conflict",
        again == (row, True)
        and isinstance(moved, lp.LeaseStoreRefused)
        and moved.code == "holder_conflict",
    )
    check(
        "row-level security: another organization cannot see the lease",
        SqlJobLeaseStore(factory, org_b, request_id="req-0054").find(res) is None,
    )
    denied = env.app_fails(
        org_a,
        f"UPDATE {leases} SET scope_digest = :d WHERE id = CAST(:i AS uuid)",
        d=other,
        i=row.lease_record_id,
    )
    check(
        f"as sovra_app: UPDATE of scope_digest is refused (no column grant) ({denied})",
        denied is not None and "permission denied" in denied,
    )

    def owner_update(org: uuid.UUID, sql: str, **params: Any) -> str | None:
        try:
            with owner.begin() as conn:
                conn.execute(
                    text("SELECT set_config('app.current_organization_id', :o, true)"),
                    {"o": str(org)},
                )
                conn.execute(text(sql), params)
        except Exception as exc:  # noqa: BLE001
            return str(exc)
        return None

    for label, sql, params in (
        (
            "rewritten",
            f"UPDATE {leases} SET scope_digest = :d WHERE id = CAST(:i AS uuid)",
            {"d": other},
        ),
        (
            "cleared to NULL",
            f"UPDATE {leases} SET scope_digest = NULL WHERE id = CAST(:i AS uuid)",
            {},
        ),
        (
            "rewritten on release",
            f"UPDATE {leases} SET state = 'released', released_at = now(), scope_digest = :d "
            "WHERE id = CAST(:i AS uuid)",
            {"d": other},
        ),
    ):
        refused = owner_update(org_a, sql, i=row.lease_record_id, **params)
        check(
            f"even the owner: a digest {label} is refused by the one-way trigger ({refused})",
            refused is not None and "compute_device_lease_immutable" in refused,
        )
    for label, digest, provider in (
        ("an upper-case digest", right.upper(), "byoc_kubernetes"),
        ("a 63-character digest", right[:63], "byoc_kubernetes"),
    ):
        refused = env.app_fails(
            org_a,
            f"INSERT INTO {leases} (id, organization_id, provider, holder_ref, resource_id, "
            "scope_digest, state, created_by) VALUES (gen_random_uuid(), :o, :p, :h, :r, :d, "
            "'active', 'test')",
            o=str(org_a),
            p=provider,
            h=f"h-{uuid.uuid4().hex[:8]}",
            r=str(uuid.uuid4()),
            d=digest,
        )
        check(
            f"CHECK: {label} is refused ({refused})",
            refused is not None and "ck_compute_device_leases_scope_digest" in refused,
        )
    refused = env.app_fails(
        org_a,
        f"INSERT INTO {leases} (id, organization_id, provider, device_uuid, device_index, "
        "device_name, device_memory_total_bytes, holder_ref, min_vram_bytes, scope_digest, state, "
        "created_by) VALUES (gen_random_uuid(), :o, 'local_nvidia', 'GPU-0054', 0, 'sim', 1, :h, "
        "1, :d, 'active', 'test')",
        o=str(org_a),
        h=f"h-{uuid.uuid4().hex[:8]}",
        d=right,
    )
    check(
        f"CHECK: a local_nvidia lease can never carry a scope digest ({refused})",
        refused is not None and "ck_compute_device_leases_scope_digest" in refused,
    )
    released = jobs.release(
        uuid.UUID(row.lease_record_id), holder_ref=row.holder_ref, fencing_epoch=row.fencing_epoch
    )
    check(
        "the lease releases as before and keeps its digest",
        released[0].state == "released" and released[0].scope_digest == right,
    )
    newer, _ = jobs.acquire("holder-0054-b", res, right)
    newest = jobs.find(res)
    check(
        "a second lease of the same Job: find answers the newest (by the epoch sequence)",
        newest is not None
        and (newest.lease_record_id, newest.state) == (newer.lease_record_id, "active")
        and newer.fencing_epoch > row.fencing_epoch,
    )
    down = p2._alembic(["downgrade", "0053_preflight_calibrations"], migration_url)
    check(
        f"a downgrade below 0054 is refused while a lease carries a digest\n{down.stderr[-300:]}",
        down.returncode != 0 and "compute_device_leases_scope_digest_present" in down.stderr,
    )
    flags = env.rows("SELECT relforcerowsecurity FROM pg_class WHERE relname = :t", t=leases)[0]
    check(
        "...and FORCE row-level security is still on after the refused downgrade",
        flags["relforcerowsecurity"] is True,
    )
    column = env.rows(
        "SELECT 1 FROM information_schema.columns WHERE table_name = :t "
        "AND column_name = 'scope_digest'",
        t=leases,
    )
    check("...and the column and the lease's digest are still there", len(column) == 1)


if __name__ == "__main__":
    main()
