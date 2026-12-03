# ruff: noqa: E501
"""FTF-0809-P2 real proof: the orphan sweep's claim of a local device lease that NEVER beat, on
PostgreSQL 16 as the restricted `sovra_app` role (migration `0057_unbeaten_lease_claims` on
FTF-0802's `0056_compute_lease_heartbeats`).

- migrations, pinned by name (never "the current head"): the chain 0055 -> 0056 -> 0057; the
  downgrade to 0056 is REFUSED while a claim row exists; once none exists it restores 0056's guard
  function byte for byte, the eight NOT NULLs, and drops the kind CHECK; upgrade again;
- catalog (Law 18): RLS ENABLED + FORCED, one tenant_isolation policy, the same grants as 0056;
- a claim inside the first-beat window is `not_expired`; a claim of another tenant's lease is
  `lease_not_found`; a beat row cannot be forged into a claim shape (CHECK);
- the race, both interleavings forced (Postgres `now()` is the transaction's start time):
  beat first: an uncommitted first beat makes the claim WAIT, and when it commits the claim
  loses (`lease_has_heartbeat`), the lease untouched; claim first: an uncommitted claim makes a
  first beat (begun inside the window) WAIT, and when the claim commits the beat fails on the key;
  a later real beat is `lease_reaped`; the claim released nothing (the lease is still active);
- FTF-0802's reaper never lists a claim row (`expired_leases`), and its unbeaten list drops it;
- the real CLI `device-lease sweep`: a never-beaten lease of a configured organization is claimed
  and terminated through FTF-0808 (record CLEARED, project "unbound", lease released); a beating
  lease and another organization's unbeaten lease (not configured) are untouched; no organization
  configured is BLOCKED + alert, exit 3.

The GPU is simulated (owner rule 2026-12-02): the leases are on simulated device inventory.
Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD, on a Postgres instance of
its own (roles are cluster-wide). Run: `uv run python3 tests/integration/test_ftf_0809_p2_unbeaten.py`.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import sys
import threading
import time
import uuid
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, cast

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


p2 = _load("ftf0803p2_real_for_0809p2", "tests/integration/test_ftf_0803_p2_device_leases.py")
m56 = _load("m0056_for_0809p2", "apps/api/alembic/versions/0056_compute_lease_heartbeats.py")
m57 = _load("m0057_for_0809p2", "apps/api/alembic/versions/0057_unbeaten_lease_claims.py")

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import __main__ as cli_module  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import worker_heartbeat as wh  # noqa: E402
from workers.training.device_lease_binding import SqlLeaseStore  # noqa: E402
from workers.training.unbeaten_claim_binding import SqlUnbeatenClaims  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.compute import unbeaten_claim_store as ucs  # noqa: E402
from app.compute.device_lease_store import DeviceLeaseActor  # noqa: E402
from app.compute.lease_heartbeat_store import HeartbeatSettings, expired_leases  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402

CID = "FTF-0809-P2"
PARENT = "0055_serving_deployments"
BASE = "0056_compute_lease_heartbeats"
REVISION = "0057_unbeaten_lease_claims"
TABLE = "compute_lease_heartbeats"
FAST = HeartbeatSettings(interval_seconds=5, expiry_seconds=10)
FAILURES: list[str] = []
CHECKS = [0]


def check(description: str, condition: object) -> None:
    CHECKS[0] += 1
    ok = bool(condition)
    print(f"[{'PASS' if ok else 'FAIL'}] {description}")
    if not ok:
        FAILURES.append(f"FAIL [{CID}] {description}")


def _finish() -> None:
    if FAILURES:
        print(f"{CID} unbeaten-claim real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} unbeaten-claim real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def _function_body(sql: str) -> str:
    return sql.split("$$")[1]


# FTF-0802-F1 (CLAUDE.md "GPU evidence until release"): a local terminate kills and verifies the
# lease's trainers and the device free on THIS host before it releases. The GPU is simulated here:
# nvidia-smi is a scripted HostAccess and the trainer facts are a fake (no trainer recorded, reap
# due). Production never fakes a GPU: the product path leaves `host` None and probes the machine.
GPU_LIST_ARGV = ("nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader")
GPU_APPS_ARGV = ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader")
GPU_DEVICES_ARGV = ("nvidia-smi", "--query-compute-apps=gpu_uuid", "--format=csv,noheader")


class ScriptedHost:
    """A simulated host: `gpus` is nvidia-smi's device list, `apps` its compute-apps listing."""

    def __init__(self, gpus: str, apps: str = "") -> None:
        self.answers = {GPU_LIST_ARGV: gpus, GPU_APPS_ARGV: apps}
        self.calls: list[tuple[str, ...]] = []

    def run(self, argv: Any, timeout: float) -> Any:
        from workers.training.nvidia_environment_validation import CommandResult

        argv = tuple(argv)
        self.calls.append(argv)
        out = self.answers.get(argv)
        if argv == GPU_DEVICES_ARGV:
            # FTF-0809-P3's per-pass GPU check: the devices of the same compute-apps listing.
            apps = self.answers.get(GPU_APPS_ARGV)
            out = (
                None
                if apps is None
                else "".join(
                    line.split(",")[0].strip() + "\n" for line in apps.splitlines() if line.strip()
                )
            )
        if out is None:
            return CommandResult(returncode=9, stdout="", stderr="simulated failure")
        return CommandResult(returncode=0, stdout=out, stderr="")


class NoTrainerFacts:
    """Fake termination facts: no trainer recorded for any lease; reap-due as scripted."""

    def __init__(self, reap_due: bool) -> None:
        self.due = reap_due
        self.asked: list[str] = []

    def trainers(self, lease_id: uuid.UUID) -> list[Any]:
        self.asked.append(str(lease_id))
        return []

    def reap_due(self, lease_id: uuid.UUID) -> bool:
        return self.due


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    done = p2._alembic(["upgrade", REVISION], migration_url)
    check(f"alembic upgrade {REVISION}\n{done.stderr[-1500:]}", done.returncode == 0)
    # Pinned by name: a database already past it (0058, FTF-0802-F1, from an earlier proof in the
    # same job) is brought back down to exactly this revision, never left above it.
    done = p2._alembic(["downgrade", REVISION], migration_url)
    check(
        f"alembic downgrade {REVISION} (exactly this revision)\n{done.stderr[-1500:]}",
        done.returncode == 0,
    )
    chain = p2._alembic(["history", "-r", f"{PARENT}:{REVISION}"], migration_url).stdout
    check(
        f"the chain is {PARENT} -> {BASE} -> {REVISION} ({chain.strip()!r})",
        f"{PARENT} -> {BASE}" in chain and f"{BASE} -> {REVISION}" in chain,
    )
    if FAILURES:
        _finish()

    owner = create_engine(migration_url)
    app_url = p2._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url, pool_size=16, max_overflow=8))
    env = p2.Env(owner, factory)

    def guard_body() -> str:
        return env.rows(
            "SELECT prosrc FROM pg_proc WHERE proname = 'compute_lease_heartbeats_guard'"
        )[0]["prosrc"]

    def nullable() -> dict[str, str]:
        found = env.rows(
            "SELECT column_name, is_nullable FROM information_schema.columns WHERE table_name = :t",
            t=TABLE,
        )
        return {r["column_name"]: r["is_nullable"] for r in found}

    # --- catalog (Law 18) ---
    flags = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=TABLE
    )[0]
    check(
        f"{TABLE}: RLS still ENABLED and FORCED",
        flags == {"relrowsecurity": True, "relforcerowsecurity": True},
    )
    policies = env.rows("SELECT policyname, cmd FROM pg_policies WHERE tablename = :t", t=TABLE)
    check(
        "one tenant_isolation policy (unchanged)",
        [(p["policyname"], p["cmd"]) for p in policies] == [("tenant_isolation", "ALL")],
    )
    for privilege, expected in (
        ("SELECT", True),
        ("INSERT", True),
        ("UPDATE", False),
        ("DELETE", False),
    ):
        got = env.rows(
            "SELECT has_table_privilege('sovra_app', :t, :p) AS ok", t=TABLE, p=privilege
        )
        check(
            f"sovra_app table-level {privilege} is {expected} (unchanged)", got[0]["ok"] is expected
        )
    check("the guard function is 0057's", guard_body() == _function_body(m57.GUARD_0057))
    check(
        "the eight beat columns are nullable, the kind CHECK is installed",
        all(nullable()[c] == "YES" for c in m57.BEAT_COLUMNS)
        and bool(env.rows("SELECT 1 FROM pg_constraint WHERE conname = :c", c=m57.KIND)),
    )

    # The code under test is head's: 0058 (FTF-0802-F1) keeps 0057's claim rules but judges a
    # never-beaten lease by its OWN first-beat window (stored at acquire) plus one interval of
    # grace. The migration checks above and below stay pinned to 0057 by name.
    done = p2._alembic(["upgrade", "head"], migration_url)
    check(
        f"alembic upgrade head for the behaviour proofs\n{done.stderr[-800:]}", done.returncode == 0
    )

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme 0809p2 {suffix}", slug=f"acme-0809p2-{suffix}"),
            Organization(name=f"Globex 0809p2 {suffix}", slug=f"globex-0809p2-{suffix}"),
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id
    # Each lease's first-beat window is the acquiring worker's expiry (FAST), as in production.
    leases_a = SqlLeaseStore(
        factory, org_a, request_id="req-0809p2", first_beat_seconds=FAST.expiry_seconds
    )
    leases_b = SqlLeaseStore(
        factory, org_b, request_id="req-0809p2-b", first_beat_seconds=FAST.expiry_seconds
    )

    def device(n: int) -> Any:
        return lp.InventoryDevice(
            n,
            "SIMULATED GPU (FTF-0809-P2)",
            f"GPU-sim-0809p2-{suffix}-{n}",
            "535",
            80 << 30,
            79 << 30,
            (8, 0),
            True,
        )

    def acquire(store: Any, holder: str, n: int) -> Any:
        held, _ = store.acquire(holder, 10 << 30, (device(n),))
        return held

    def age(lease_id: str, seconds: float) -> None:
        """The lease acquired `seconds` ago (owner, past the one-way trigger): the clock moved."""
        with owner.begin() as conn:
            conn.execute(text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                text(
                    "UPDATE compute_device_leases SET acquired_at = now() - make_interval(secs => :s) "
                    "WHERE id = CAST(:i AS uuid)"
                ),
                {"s": seconds, "i": lease_id},
            )

    def lease_state(lease_id: str) -> str:
        return env.rows(
            "SELECT state FROM compute_device_leases WHERE id = CAST(:i AS uuid)", i=lease_id
        )[0]["state"]

    def hb_row(lease_id: str) -> Any:
        found = env.rows(f"SELECT * FROM {TABLE} WHERE lease_id = CAST(:l AS uuid)", l=lease_id)
        return found[0] if found else None

    def claims(org: uuid.UUID) -> SqlUnbeatenClaims:
        return SqlUnbeatenClaims(
            factory, org, settings=FAST, server_key=None, request_id=f"claim-{uuid.uuid4()}"
        )

    def refused(fn: Any) -> str | None:
        try:
            fn()
        except wh.HeartbeatRefused as exc:
            return exc.code
        return None

    def app_session(org: uuid.UUID) -> Session:
        session = factory()
        session.execute(
            text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org)}
        )
        return session

    def raw_beat(session: Session, held: Any, org: uuid.UUID) -> None:
        session.execute(
            text(
                f"INSERT INTO {TABLE} (lease_id, organization_id, project_id, job_id, provider, holder_ref, "
                "fencing_epoch, worker_id, seq, last_state, sent_at, valid_until, interval_seconds, "
                "expiry_seconds, beat_sha256) VALUES (CAST(:l AS uuid), CAST(:o AS uuid), CAST(:p AS uuid), "
                "CAST(:j AS uuid), 'local_nvidia', :h, :e, 'worker-1', 1, 'running', now(), "
                "now() + interval '60 seconds', 5, 10, :d)"
            ),
            {
                "l": held.lease_id,
                "o": str(org),
                "p": str(uuid.uuid4()),
                "j": str(uuid.uuid4()),
                "h": held.holder_ref,
                "e": held.fencing_epoch,
                "d": "a" * 64,
            },
        )

    # --- refusals ---
    young = acquire(leases_a, "holder-young", 0)
    check(
        "a claim inside the first-beat window is not_expired; nothing written",
        refused(lambda: claims(org_a).claim_unbeaten(uuid.UUID(young.lease_id), "local_nvidia"))
        == "not_expired"
        and hb_row(young.lease_id) is None,
    )
    age(young.lease_id, 3600)
    check(
        "another tenant's claim of the lease reads lease_not_found",
        refused(lambda: claims(org_b).claim_unbeaten(uuid.UUID(young.lease_id), "local_nvidia"))
        == "lease_not_found",
    )
    fresh = acquire(leases_a, "holder-fresh", 4)  # inside its window: only the CHECK can refuse
    with app_session(org_a) as s:
        try:
            s.execute(
                text(
                    f"INSERT INTO {TABLE} (lease_id, organization_id, provider, holder_ref, fencing_epoch, "
                    "interval_seconds, expiry_seconds) VALUES (CAST(:l AS uuid), CAST(:o AS uuid), "
                    "'local_nvidia', :h, :e, 5, 10)"
                ),
                {
                    "l": fresh.lease_id,
                    "o": str(org_a),
                    "h": fresh.holder_ref,
                    "e": fresh.fencing_epoch,
                },
            )
            s.commit()
            shapeless = None
        except IntegrityError as exc:
            shapeless = str(exc.orig)
    check(
        f"a row with no beat and no claim is refused by the kind CHECK ({str(shapeless)[:80]})",
        shapeless is not None and m57.KIND in shapeless and hb_row(fresh.lease_id) is None,
    )

    # --- the kind CHECK in both directions: as the app role (trigger + CHECK) and as the owner with
    # triggers off (the CHECK alone) ---
    half = acquire(leases_a, "holder-half", 5)  # inside its window: the trigger lets a beat through
    columns = (
        "lease_id, organization_id, project_id, job_id, provider, holder_ref, fencing_epoch, "
        "worker_id, seq, last_state, sent_at, valid_until, interval_seconds, expiry_seconds, "
        "beat_sha256, reaped_at, reap_request_id"
    )

    def row_values(**over: Any) -> dict[str, Any]:
        base = {
            "l": half.lease_id,
            "o": str(org_a),
            "p": str(uuid.uuid4()),
            "j": str(uuid.uuid4()),
            "h": half.holder_ref,
            "e": half.fencing_epoch,
            "w": "worker-1",
            "q": 1,
            "st": "running",
            "d": "a" * 64,
            "ra": None,
            "rr": None,
        }
        base.update(over)
        return base

    insert = (
        f"INSERT INTO {TABLE} ({columns}) VALUES (CAST(:l AS uuid), CAST(:o AS uuid), "
        "CAST(:p AS uuid), CAST(:j AS uuid), 'local_nvidia', :h, :e, :w, CAST(:q AS bigint), :st, "
        "CASE WHEN CAST(:q AS bigint) IS NULL THEN NULL ELSE now() END, "
        "CASE WHEN CAST(:q AS bigint) IS NULL THEN NULL ELSE now() + interval '60 seconds' END, "
        "5, 10, :d, "
        "CAST(:ra AS timestamptz), :rr)"
    )

    def as_app(**over: Any) -> str | None:
        with app_session(org_a) as s:
            try:
                s.execute(text(insert), row_values(**over))
                s.commit()
            except IntegrityError as exc:
                return str(exc.orig)
        return None

    def as_owner(**over: Any) -> str | None:
        try:
            with owner.begin() as conn:
                conn.execute(text("SET LOCAL session_replication_role = replica"))
                conn.execute(text(insert), row_values(**over))
                conn.rollback()
        except IntegrityError as exc:
            return str(exc.orig)
        return None

    for who, attempt in (("sovra_app", as_app), ("the owner, triggers off", as_owner)):
        beat_missing = attempt(q=None)  # a beat row with seq (and its times) left NULL
        claim_with_job = attempt(
            p=None, w=None, q=None, st=None, d=None, ra="2026-12-02T00:00:00Z", rr="r"
        )
        check(
            f"{who}: a beat row missing a beat column is refused by the kind CHECK",
            beat_missing is not None
            and (m57.KIND in beat_missing or "not_expired" in beat_missing),
        )
        check(
            f"{who}: a claim row carrying a beat column (job_id) is refused",
            claim_with_job is not None
            and (m57.KIND in claim_with_job or "lease_heartbeat_immutable" in claim_with_job),
        )
    check(
        "...as the owner the refusal is the CHECK itself (no trigger ran)",
        m57.KIND in str(as_owner(q=None))
        and m57.KIND
        in str(
            as_owner(p=None, w=None, q=None, st=None, d=None, ra="2026-12-02T00:00:00Z", rr="r")
        ),
    )
    check("...and nothing was written", hb_row(half.lease_id) is None)
    check(
        "a complete beat row (0056's rules, byte for byte) is still accepted for a fresh lease",
        as_app() is None and hb_row(half.lease_id)["seq"] == 1,
    )

    # --- the race, beat first: the claim waits, then loses; the lease is untouched ---
    racer_lease = acquire(leases_a, "holder-race-1", 1)
    age(racer_lease.lease_id, FAST.expiry_seconds - 2)
    beat_tx = app_session(org_a)
    raw_beat(beat_tx, racer_lease, org_a)  # inside the window, not committed yet
    # The window closes while the beat is in flight, and (FTF-0802-F1) the claim's grace of one
    # interval passes too.
    time.sleep(3 + FAST.interval_seconds)
    result: list[Any] = []

    def claim_racer() -> None:
        result.append(
            refused(
                lambda: claims(org_a).claim_unbeaten(
                    uuid.UUID(racer_lease.lease_id), "local_nvidia"
                )
            )
        )

    racer = threading.Thread(target=claim_racer)
    racer.start()
    time.sleep(1.5)
    waited = racer.is_alive()
    beat_tx.commit()
    beat_tx.close()
    racer.join(15)
    row = hb_row(racer_lease.lease_id)
    check(
        f"beat first: the claim WAITED on the in-flight first beat, then lost ({waited}, {result})",
        waited and result == ["lease_has_heartbeat"],
    )
    check(
        "...the beat's row stands, the lease is still active and was not claimed",
        row is not None
        and row["job_id"] is not None
        and row["reaped_at"] is None
        and lease_state(racer_lease.lease_id) == "active",
    )

    # --- the race, claim first: a first beat begun inside the window waits, then loses ---
    claim_lease = acquire(leases_a, "holder-race-2", 2)
    age(claim_lease.lease_id, FAST.expiry_seconds - 2)
    beat_tx = app_session(org_a)
    beat_tx.execute(text("SELECT now()"))  # its transaction time is now inside the window
    time.sleep(3 + FAST.interval_seconds)  # past the window and (FTF-0802-F1) its grace
    claim_tx = app_session(org_a)
    ucs.claim_unbeaten(
        claim_tx,
        TenantContext(organization_id=org_a),
        uuid.UUID(claim_lease.lease_id),
        provider="local_nvidia",
        settings=FAST,
        actor=DeviceLeaseActor("worker", "orphan-sweeper", "req-claim-first"),
    )  # not committed yet
    outcome: list[str] = []

    def beat_racer() -> None:
        try:
            raw_beat(beat_tx, claim_lease, org_a)
            beat_tx.commit()
            outcome.append("beat committed")
        except IntegrityError as exc:
            outcome.append(type(exc.orig).__name__)
            beat_tx.rollback()

    racer = threading.Thread(target=beat_racer)
    racer.start()
    time.sleep(1.5)
    waited = racer.is_alive()
    claim_tx.commit()
    claim_tx.close()
    racer.join(15)
    beat_tx.close()
    row = hb_row(claim_lease.lease_id)
    check(
        f"claim first: the first beat (begun inside the window) WAITED on the claim, then failed on the key ({waited}, {outcome})",
        waited and outcome == ["UniqueViolation"],
    )
    check(
        "...the claim row stands (no beat columns, reaped), and the claim released nothing",
        row is not None
        and row["job_id"] is None
        and row["reaped_at"] is not None
        and lease_state(claim_lease.lease_id) == "active",
    )
    with app_session(org_a) as s:
        try:
            s.execute(
                text(f"UPDATE {TABLE} SET seq = 2 WHERE lease_id = CAST(:l AS uuid)"),
                {"l": claim_lease.lease_id},
            )
            s.commit()
            late = None
        except IntegrityError as exc:
            late = str(exc.orig)
    check(
        f"a later beat on the claimed lease is refused lease_heartbeat_reaped ({str(late)[:60]})",
        late is not None and "lease_heartbeat_reaped" in late,
    )

    # --- FTF-0802's reaper never takes a claim row; the unbeaten list drops it ---
    with app_session(org_a) as s:
        listed = [
            e.lease_id
            for e in expired_leases(
                s, TenantContext(organization_id=org_a), provider="local_nvidia"
            )
        ]
    check(
        "FTF-0802's expired_leases does not list the claim row", claim_lease.lease_id not in listed
    )
    check(
        "...and the claimed lease leaves the unbeaten list; claimed_unbeaten lists it",
        claim_lease.lease_id not in claims(org_a).unbeaten("local_nvidia")
        and claim_lease.lease_id
        in [c.lease_id for c in claims(org_a).claimed_unbeaten("local_nvidia")],
    )

    # --- the real CLI sweep ---
    other = acquire(leases_b, "holder-b", 3)
    age(other.lease_id, 3600)
    cli_env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "5",
        "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "10",
    }

    # Every device this proof acquires (0-6) is listed on the simulated host.
    host = ScriptedHost(gpus="".join(f"{device(n).uuid}\n" for n in range(10)))
    facts = NoTrainerFacts(reap_due=True)

    def cli(
        *argv: str, environ: dict[str, str] = cli_env
    ) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
        out, err = io.StringIO(), io.StringIO()
        saved_facts = cli_module.TRAINER_FACTS
        cli_module.TRAINER_FACTS = cast(Any, lambda environ, org: facts)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli_module.main(
                    ["device-lease", "sweep", *argv], environ, host=cast(Any, host)
                )
        finally:
            cli_module.TRAINER_FACTS = saved_facts
        lines = [json.loads(x) for x in out.getvalue().splitlines() if x.startswith("{")]
        events = [json.loads(x) for x in err.getvalue().splitlines() if x.startswith("{")]
        return rc, lines, events

    def record_of(lease_id: str) -> list[dict[str, Any]]:
        return env.rows(
            "SELECT lease_id, state, project_id, pending_charges_open FROM "
            "compute_reconciliation_records WHERE lease_id = :l",
            l=lease_id,
        )

    # FTF-0802-F1: a claimed lease whose device cannot be verified free (a compute process still
    # on it) is NOT released: RECONCILIATION_REQUIRED with the charge open, the lease still active.
    host.answers[GPU_APPS_ARGV] = f"{device(0).uuid}, 4242\n{device(2).uuid}, 4343\n"
    rc, lines, events = cli("--organization-id", str(org_a), "--max-attempts", "1")
    org_result = (lines[0].get("organizations") or [{}])[0] if lines else {}
    by_lease = {
        f["lease_id"]: (f["classification"], f["code"]) for f in org_result.get("findings", [])
    }
    unverified = record_of(young.lease_id)
    check(
        f"FTF-0802-F1: the device still in use -> the claimed lease is not released, its record "
        f"RECONCILIATION_REQUIRED with the charge open ({rc} {by_lease} {unverified})",
        by_lease.get(young.lease_id, ("",))[0] == "orphan_unresolved"
        and by_lease.get(claim_lease.lease_id, ("",))[0] == "orphan_unresolved"
        and lease_state(young.lease_id) == "active"
        and lease_state(claim_lease.lease_id) == "active"
        and [(r["state"], r["pending_charges_open"]) for r in unverified]
        == [("RECONCILIATION_REQUIRED", True)]
        and young.lease_id in facts.asked
        and GPU_APPS_ARGV in host.calls,
    )
    host.answers[GPU_APPS_ARGV] = ""

    rc, lines, events = cli("--organization-id", str(org_a), "--max-attempts", "1")
    org_result = (lines[0].get("organizations") or [{}])[0] if lines else {}
    by_lease = {f["lease_id"]: f["classification"] for f in org_result.get("findings", [])}
    check(
        f"CLI sweep: exit 0; the never-beaten leases cleared, the beating one untouched ({rc} {by_lease})",
        rc == 0
        and by_lease.get(young.lease_id) == "unbeaten_cleared"
        and by_lease.get(claim_lease.lease_id) == "unbeaten_cleared"
        and racer_lease.lease_id not in by_lease,
    )
    check(
        "...the cleared leases are released; the beating lease and the other organization's are active",
        lease_state(young.lease_id) == "released"
        and lease_state(claim_lease.lease_id) == "released"
        and lease_state(racer_lease.lease_id) == "active"
        and lease_state(other.lease_id) == "active",
    )
    records = record_of(young.lease_id)
    check(
        f"...through FTF-0808 (the same record re-driven): the record is CLEARED, project 'unbound', no charge open ({records})",
        len(records) == 1
        and records[0]["state"] == "CLEARED"
        and records[0]["project_id"] == "unbound"
        and records[0]["pending_charges_open"] is False,
    )
    # Two organizations in one run (review round 1): each is swept with ITS OWN claim, lease
    # and record stores. Listed B first, so a store bound to the first organization would miss
    # A's lease (or write A's record under B, which row-level security refuses).
    second_a = acquire(leases_a, "holder-a2", 6)
    age(second_a.lease_id, 3600)
    rc, lines, events = cli(
        "--organization-id", str(org_b), "--organization-id", str(org_a), "--max-attempts", "1"
    )
    swept = {
        o.get("organization_id"): {
            f["lease_id"]: f["classification"] for f in o.get("findings", [])
        }
        for o in (lines[0].get("organizations") or [] if lines else [])
    }
    owners = {
        r["lease_id"]: (str(r["organization_id"]), r["state"])
        for r in env.rows(
            "SELECT lease_id, organization_id, state FROM compute_reconciliation_records "
            "WHERE lease_id IN (:a, :b)",
            a=second_a.lease_id,
            b=other.lease_id,
        )
    }
    check(
        f"two organizations in one CLI run: each never-beaten lease cleared under its own "
        f"organization, each record written in its own tenant ({rc} {swept} {owners})",
        rc == 0
        and swept.get(str(org_a)) == {second_a.lease_id: "unbeaten_cleared"}
        and swept.get(str(org_b)) == {other.lease_id: "unbeaten_cleared"}
        and lease_state(second_a.lease_id) == "released"
        and lease_state(other.lease_id) == "released"
        and owners
        == {
            second_a.lease_id: (str(org_a), "CLEARED"),
            other.lease_id: (str(org_b), "CLEARED"),
        },
    )
    rc, lines, events = cli(environ={**cli_env, "SOVRA_SWEEP_ORGANIZATIONS": ""})
    check(
        "no organization configured: exit 3, BLOCKED, one organizations_not_configured alert",
        rc == 3
        and lines
        and lines[0].get("status") == "BLOCKED"
        and [e.get("code") for e in events if e.get("event") == "sweeper_alert"]
        == ["organizations_not_configured"],
    )

    # --- FTF-0809-P3-F1: an unfinished local record is re-driven by the next pass ---
    # A pass killed after the release and before the CLEARED write leaves the record TERMINATING
    # with the lease released (the claim list no longer shows it). Each organization's record is
    # written through its own tenant's store, as a crashed run would have left it.
    from workers.training import verified_termination as vt
    from workers.training.reconciliation_binding import SqlReconciliationStore

    stranded: dict[str, Any] = {}
    for org, leases, holder, n in (
        (org_a, leases_a, "holder-f1-a", 0),
        (org_b, leases_b, "holder-f1-b", 3),
    ):
        lease = acquire(leases, holder, n)
        store = SqlReconciliationStore(
            factory, org, scope=vt.scope_digest("local_nvidia"), request_id="req-f1"
        )
        key = f"{org}/{lease.lease_id}/{lease.lease_id}"
        asyncio.run(store.read(key))
        asyncio.run(
            store.write(
                vt.ReconciliationRecord(
                    key=key,
                    organization_id=str(org),
                    project_id="unbound",
                    job_id=lease.lease_id,
                    lease_id=lease.lease_id,
                    provider="local_nvidia",
                    state="TERMINATING",
                    attempts=0,
                    last_code="intent",
                    pending_charges_open=True,
                    request_id="req-f1",
                )
            )
        )
        leases.release(
            uuid.UUID(lease.lease_id), holder_ref=holder, fencing_epoch=lease.fencing_epoch
        )
        stranded[str(org)] = lease
    a_lease, b_lease = stranded[str(org_a)], stranded[str(org_b)]
    seen_by_a = asyncio.run(
        SqlReconciliationStore(
            factory, org_a, scope=vt.scope_digest("local_nvidia"), request_id="req-f1-list"
        ).list_open("local_nvidia")
    )
    check(
        "F1: as sovra_app, organization A's open local records do not include B's",
        b_lease.lease_id not in {r.lease_id for r in seen_by_a}
        and a_lease.lease_id in {r.lease_id for r in seen_by_a},
    )
    rc, lines, events = cli("--organization-id", str(org_a), "--max-attempts", "1")
    org_result = (lines[0].get("organizations") or [{}])[0] if lines else {}
    by_lease = {f["lease_id"]: f["classification"] for f in org_result.get("findings", [])}
    check(
        f"F1: the next pass re-drives A's TERMINATING record of a released lease to CLEARED "
        f"(charge closed), exit 0 ({rc} {by_lease} {record_of(a_lease.lease_id)})",
        rc == 0
        and by_lease.get(a_lease.lease_id) == "record_cleared"
        and [(r["state"], r["pending_charges_open"]) for r in record_of(a_lease.lease_id)]
        == [("CLEARED", False)],
    )
    check(
        "F1: ...B's open record is neither seen nor touched by A's pass (still TERMINATING)",
        b_lease.lease_id not in by_lease
        and [r["state"] for r in record_of(b_lease.lease_id)] == ["TERMINATING"],
    )
    rc, lines, events = cli("--organization-id", str(org_b), "--max-attempts", "1")
    org_result = (lines[0].get("organizations") or [{}])[0] if lines else {}
    by_lease = {f["lease_id"]: f["classification"] for f in org_result.get("findings", [])}
    check(
        "F1: B's own pass clears B's record",
        by_lease.get(b_lease.lease_id) == "record_cleared"
        and [r["state"] for r in record_of(b_lease.lease_id)] == ["CLEARED"],
    )

    def write_record(org: Any, lease_id: str, state: str, attempts: int, code: str) -> None:
        store = SqlReconciliationStore(
            factory, org, scope=vt.scope_digest("local_nvidia"), request_id="req-f1-prior"
        )
        key = f"{org}/{lease_id}/{lease_id}"
        asyncio.run(store.read(key))
        asyncio.run(
            store.write(
                vt.ReconciliationRecord(
                    key=key,
                    organization_id=str(org),
                    project_id="unbound",
                    job_id=lease_id,
                    lease_id=lease_id,
                    provider="local_nvidia",
                    state=state,
                    attempts=attempts,
                    last_code=code,
                    pending_charges_open=True,
                    request_id="req-f1-prior",
                )
            )
        )

    def stored(lease_id: str) -> list[tuple[Any, ...]]:
        return [
            (str(r["organization_id"]), r["state"], r["attempts"], r["last_code"], r["request_id"])
            for r in env.rows(
                "SELECT organization_id, state, attempts, last_code, request_id FROM "
                "compute_reconciliation_records WHERE lease_id = :l",
                l=lease_id,
            )
        ]

    # An earlier RECONCILIATION_REQUIRED record (attempts 3) of a released lease: the generation-
    # fenced store takes the re-drive's CLEARED as an update of the stored generation.
    rr = acquire(leases_a, "holder-f1-rr", 7)
    leases_a.release(
        uuid.UUID(rr.lease_id), holder_ref="holder-f1-rr", fencing_epoch=rr.fencing_epoch
    )
    write_record(org_a, rr.lease_id, "RECONCILIATION_REQUIRED", 3, "attempts_exhausted")
    rc, lines, events = cli("--organization-id", str(org_a), "--max-attempts", "1")
    org_result = (lines[0].get("organizations") or [{}])[0] if lines else {}
    by_lease = {f["lease_id"]: f["classification"] for f in org_result.get("findings", [])}
    check(
        f"F1: an earlier RECONCILIATION_REQUIRED record is re-driven to CLEARED on Postgres "
        f"({rc} {by_lease} {stored(rr.lease_id)})",
        rc == 0
        and by_lease.get(rr.lease_id) == "record_cleared"
        and [s[:2] for s in stored(rr.lease_id)] == [(str(org_a), "CLEARED")],
    )

    # A record in A's tenant naming B's lease: as sovra_app, A's lease store cannot see B's
    # lease, so there is no holder to bind a terminate to. Alerted, needs attention, nothing
    # terminated, the record left exactly as it was (Control-plane ruling 2026-12-03).
    b_live = acquire(leases_b, "holder-f1-b-live", 8)
    write_record(org_a, b_live.lease_id, "RECONCILIATION_REQUIRED", 2, "attempts_exhausted")
    before = stored(b_live.lease_id)
    rc, lines, events = cli("--organization-id", str(org_a), "--max-attempts", "1")
    org_result = (lines[0].get("organizations") or [{}])[0] if lines else {}
    by_code = {
        f["lease_id"]: (f["classification"], f["code"]) for f in org_result.get("findings", [])
    }
    refused = [
        e.get("lease_id")
        for e in events
        if e.get("event") == "sweeper_alert" and e.get("code") == "orphan_termination_refused"
    ]
    check(
        f"F1: a record naming another organization's lease: that lease looks absent, "
        f"orphan_termination_refused, exit 3, B's lease still active, the record unchanged "
        f"({rc} {by_code} {refused} {stored(b_live.lease_id)})",
        rc == 3
        and by_code.get(b_live.lease_id) == ("orphan_unresolved", "lease_record_missing")
        and refused == [b_live.lease_id]
        and lease_state(b_live.lease_id) == "active"
        and stored(b_live.lease_id) == before
        and before
        == [(str(org_a), "RECONCILIATION_REQUIRED", 2, "attempts_exhausted", "req-f1-prior")],
    )

    # --- downgrade: refused while a claim row exists, then exact ---
    done = p2._alembic(["downgrade", REVISION], migration_url)
    check(
        f"back to {REVISION} by name for the downgrade proofs\n{done.stderr[-800:]}",
        done.returncode == 0,
    )
    down = p2._alembic(["downgrade", BASE], migration_url)
    check(
        "downgrade to 0056 is REFUSED while a claim row exists",
        down.returncode != 0 and "compute_lease_heartbeats_claim_rows_present" in down.stderr,
    )
    check("...and nothing was changed", guard_body() == _function_body(m57.GUARD_0057))
    with owner.begin() as conn:
        conn.execute(text(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY"))
        conn.execute(text(f"DELETE FROM {TABLE} WHERE job_id IS NULL"))
        conn.execute(text(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY"))
    down = p2._alembic(["downgrade", BASE], migration_url)
    check(
        f"with no claim row, downgrade to 0056 succeeds\n{down.stderr[-800:]}", down.returncode == 0
    )
    check(
        "...it restores 0056's guard function byte for byte",
        guard_body() == _function_body(m56.GUARD_SQL) == _function_body(m57.GUARD_0056),
    )
    check(
        "...the eight NOT NULLs, and the kind CHECK is gone",
        all(nullable()[c] == "NO" for c in m57.BEAT_COLUMNS)
        and not env.rows("SELECT 1 FROM pg_constraint WHERE conname = :c", c=m57.KIND),
    )
    flags = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=TABLE
    )[0]
    check(
        "...RLS still ENABLED and FORCED",
        flags == {"relrowsecurity": True, "relforcerowsecurity": True},
    )
    up = p2._alembic(["upgrade", REVISION], migration_url)
    check(
        f"upgrade to {REVISION} again",
        up.returncode == 0 and guard_body() == _function_body(m57.GUARD_0057),
    )
    _finish()


if __name__ == "__main__":
    main()
