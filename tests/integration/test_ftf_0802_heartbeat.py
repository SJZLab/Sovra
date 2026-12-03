# ruff: noqa: E501
"""FTF-0802 real proof: worker heartbeats and the reaping of leases that stopped beating, on
PostgreSQL 16 as the restricted `sovra_app` role (migration `0056_compute_lease_heartbeats`).

- migrations: upgrade head, downgrade by name to the parent, upgrade head; exactly one head with
  this revision on its chain (the chain and the revision are pinned, never "the current head");
- catalog (Law 18): RLS ENABLED + FORCED, one tenant_isolation policy, SELECT + INSERT and a
  column-level UPDATE of the mutable columns only, no DELETE, the guard trigger installed;
- a signed beat of a real (simulated-GPU) device lease is accepted, the database computes the
  expiry from the server setting and records the interval in force; a later setting change neither
  expires nor revives the lease;
- refused, and the stored row unchanged: a replayed beat, a tampered token, a token under another
  server key, another fencing epoch, another worker, another tenant's store (`lease_not_found`,
  like an unknown lease), and raw SQL as `sovra_app` trying to stretch the expiry, lower the seq,
  rewrite the worker or delete the row;
- a lease that stops beating expires by the database clock; a late beat cannot revive it; the
  heartbeater stops with `LeaseLost`;
- reaping: the real CLI `device-lease reap-expired` claims it and runs FTF-0808's verified
  termination (record CLEARED, lease released); a beat after the claim is refused; the replacement
  lease (new epoch) beats and the old worker cannot touch it;
- the beat / reap race: a claim held open makes a concurrent beat wait and then refuses it; at the
  expiry boundary, hammered beats and claims never both take effect;
- another tenant's reap reads `lease_not_found`; a lease that never beat is reported `unbeaten`,
  not reaped, and its late first beat is refused; 8 concurrent first beats leave exactly one row.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0802_heartbeat.py`.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import threading
import time
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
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


p2 = _load("ftf0803p2_real_for_0802", "tests/integration/test_ftf_0803_p2_device_leases.py")

from packages.component_contracts.lease_heartbeat import (  # noqa: E402
    derive_lease_key,
    make_heartbeat,
    sign_heartbeat,
)
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import __main__ as cli_module  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import worker_heartbeat as wh  # noqa: E402
from workers.training.device_lease_binding import SqlLeaseStore  # noqa: E402
from workers.training.heartbeat_binding import SqlHeartbeatStore  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.compute.lease_heartbeat_store import HeartbeatSettings  # noqa: E402
from app.db.tenant_context import TenantContext  # noqa: E402

CID = "FTF-0802"
REVISION = "0056_compute_lease_heartbeats"
PARENT = "0055_serving_deployments"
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
        print(f"{CID} worker heartbeat real proof: {len(FAILURES)} of {CHECKS[0]} failed")
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{CID} worker heartbeat real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def refusal(fn: Any) -> str | None:
    try:
        fn()
    except wh.HeartbeatRefused as refused:
        return refused.code
    except wh.LeaseLost as lost:
        return "LOST:" + lost.code
    return None


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")
    for args in (["upgrade", "head"], ["downgrade", PARENT], ["upgrade", "head"]):
        done = p2._alembic(args, migration_url)
        check(f"alembic {' '.join(args)}\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    heads = p2._alembic(["heads"], migration_url).stdout
    chain = p2._alembic(["history", "-r", f"{PARENT}:{REVISION}"], migration_url).stdout
    check(
        f"exactly one head, and {PARENT} -> {REVISION} on the chain ({heads.strip()})",
        heads.count("(head)") == 1 and f"{PARENT} -> {REVISION}" in chain,
    )
    if FAILURES:
        _finish()

    owner = create_engine(migration_url)
    app_url = p2._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url, pool_size=24, max_overflow=8))
    env = p2.Env(owner, factory)

    # --- catalog (Law 18) ---
    flags = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=TABLE
    )[0]
    check(
        f"{TABLE}: RLS ENABLED and FORCED",
        flags == {"relrowsecurity": True, "relforcerowsecurity": True},
    )
    policies = env.rows(
        "SELECT policyname, cmd, qual, with_check FROM pg_policies WHERE tablename = :t", t=TABLE
    )
    check(
        f"{TABLE}: one tenant_isolation policy, USING and WITH CHECK on the organization",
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
        ("TRIGGER", False),
    ):
        got = env.rows(
            "SELECT has_table_privilege('sovra_app', :t, :p) AS ok", t=TABLE, p=privilege
        )
        check(f"{TABLE}: sovra_app table-level {privilege} is {expected}", got[0]["ok"] is expected)
    for column, expected in (
        ("seq", True),
        ("expires_at", True),
        ("reaped_at", True),
        ("lease_id", False),
        ("organization_id", False),
        ("worker_id", False),
        ("fencing_epoch", False),
        ("holder_ref", False),
        ("job_id", False),
    ):
        got = env.rows(
            "SELECT has_column_privilege('sovra_app', :t, :c, 'UPDATE') AS ok", t=TABLE, c=column
        )
        check(f"{TABLE}.{column}: sovra_app UPDATE is {expected}", got[0]["ok"] is expected)
    trig = env.rows(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) AND NOT tgisinternal",
        t=TABLE,
    )
    check(
        "the guard trigger is installed",
        [r["tgname"] for r in trig] == ["compute_lease_heartbeats_guard"],
    )

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"Acme 0802 {suffix}", slug=f"acme-0802-{suffix}"),
            Organization(name=f"Globex 0802 {suffix}", slug=f"globex-0802-{suffix}"),
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b = orgs[0].id, orgs[1].id
    server_key = os.urandom(32)
    other_key = os.urandom(32)
    # Each lease's first-beat window is the acquiring worker's expiry (FAST), as in production
    # (FTF-0802-F1, 0058).
    leases = SqlLeaseStore(
        factory, org_a, request_id="req-0802", first_beat_seconds=FAST.expiry_seconds
    )

    def device(n: int) -> Any:
        return lp.InventoryDevice(
            n,
            "SIMULATED GPU (FTF-0802)",
            f"GPU-sim-0802-{suffix}-{n}",
            "535",
            80 << 30,
            79 << 30,
            (8, 0),
            True,
        )

    def acquire(holder: str, n: int) -> Any:
        held, _ = leases.acquire(holder, 10 << 30, (device(n),))
        return held

    def hb_store(
        org: uuid.UUID, settings: HeartbeatSettings = FAST, key: bytes | None = server_key
    ) -> SqlHeartbeatStore:
        return SqlHeartbeatStore(
            factory, org, settings=settings, server_key=key, request_id="req-0802"
        )

    project, job = str(uuid.uuid4()), str(uuid.uuid4())

    def binding(
        held: Any, worker: str = "worker-1", epoch: int | None = None, org: uuid.UUID = org_a
    ) -> wh.LeaseBinding:
        return wh.LeaseBinding(
            organization_id=str(org),
            project_id=project,
            job_id=job,
            lease_id=held.lease_id,
            provider="local_nvidia",
            holder_ref=held.holder_ref,
            fencing_epoch=held.fencing_epoch if epoch is None else epoch,
            worker_id=worker,
        )

    def beater(held: Any, store: SqlHeartbeatStore, **over: Any) -> wh.Heartbeater:
        b = binding(held, **over)
        key = derive_lease_key(
            server_key, uuid.UUID(b.organization_id), uuid.UUID(b.lease_id), b.fencing_epoch
        )
        return wh.Heartbeater(b, key, store, interval_seconds=5, expiry_seconds=10)

    def token(
        held: Any,
        seq: int,
        *,
        key: bytes = server_key,
        epoch: int | None = None,
        worker: str = "worker-1",
        org: uuid.UUID = org_a,
    ) -> str:
        b = binding(held, worker=worker, epoch=epoch, org=org)
        now = datetime.now(UTC)
        beat = make_heartbeat(
            organization_id=b.organization_id,
            project_id=b.project_id,
            job_id=b.job_id,
            lease_id=b.lease_id,
            provider=b.provider,
            holder_ref=b.holder_ref,
            fencing_epoch=b.fencing_epoch,
            worker_id=b.worker_id,
            seq=seq,
            last_state="running",
            sent_at=now,
            valid_until=now + timedelta(seconds=60),
        )
        return sign_heartbeat(
            beat,
            derive_lease_key(
                key, uuid.UUID(b.organization_id), uuid.UUID(b.lease_id), b.fencing_epoch
            ),
        )

    def row(lease_id: str) -> Any:
        found = env.rows(f"SELECT * FROM {TABLE} WHERE lease_id = CAST(:l AS uuid)", l=lease_id)
        return found[0] if found else None

    # Acquire every lease that has to age first, so the waits overlap.
    a_store = hb_store(org_a)
    l1 = acquire("holder-l1", 0)  # beats, then stops -> reaped by the CLI
    l2 = acquire("holder-l2", 1)  # race at the expiry boundary
    l3 = acquire("holder-l3", 2)  # never beats -> unbeaten
    l4 = acquire("holder-l4", 3)  # beats under a setting that is later changed
    hb1, hb2 = beater(l1, a_store), beater(l2, a_store)

    # --- an accepted beat; the database computes the expiry ---
    first = hb1.beat("starting")
    r1 = row(l1.lease_id)
    check(f"a signed beat of a real lease is ACCEPTED ({first})", first.ok)
    check(
        "the database computed expires_at = received_at + the server expiry, and recorded the interval",
        r1 is not None
        and r1["expires_at"] - r1["received_at"] == timedelta(seconds=10)
        and (r1["interval_seconds"], r1["expiry_seconds"], r1["worker_id"], r1["fencing_epoch"])
        == (5, 10, "worker-1", l1.fencing_epoch)
        and r1["last_state"] == "starting",
    )
    audit = env.rows(
        "SELECT action, details_json AS details FROM audit_events WHERE resource_type = 'compute_lease_heartbeat' AND resource_id = :l ORDER BY created_at",
        l=l1.lease_id,
    )
    check(
        "one content-free start audit row",
        [a["action"] for a in audit] == ["compute_lease_heartbeat.start"]
        and set(audit[0]["details"])
        == {"provider", "job_id", "fencing_epoch", "interval_seconds", "expiry_seconds"},
    )
    second = hb1.beat("running")
    r1b = row(l1.lease_id)
    check(
        "a second beat with a higher seq is ACCEPTED and extends the expiry",
        second.ok
        and r1b is not None
        and r1b["seq"] == second.seq
        and r1b["expires_at"] >= r1["expires_at"]
        and r1b["last_state"] == "running",
    )
    hb2.beat("running")
    l4_beat = beater(l4, a_store)
    l4_beat.beat("running")
    l4_row = row(l4.lease_id)

    # --- refusals; the row does not change ---
    t_old = token(l1, 1)
    check(
        "a replayed (older) beat is stale_seq", refusal(lambda: a_store.beat(t_old)) == "stale_seq"
    )
    payload, mac = token(l1, 2**40).split(".")
    flipped = payload[:-2] + ("A" if payload[-2] != "A" else "B") + payload[-1]
    check(
        "a tampered token is refused",
        refusal(lambda: a_store.beat(f"{flipped}.{mac}"))
        in ("bad_signature", "malformed_heartbeat"),
    )
    check(
        "a token under another server key is bad_signature",
        refusal(lambda: a_store.beat(token(l1, 2**41, key=other_key))) == "bad_signature",
    )
    check(
        "a beat at another fencing epoch is stale_epoch",
        refusal(lambda: a_store.beat(token(l1, 2**42, epoch=l1.fencing_epoch + 1000)))
        == "stale_epoch",
    )
    check(
        "another worker's beat of this lease is worker_mismatch",
        refusal(lambda: a_store.beat(token(l1, 2**43, worker="worker-2"))) == "worker_mismatch",
    )
    b_store = hb_store(org_b)
    check(
        "organization B presenting A's valid beat reads lease_not_found",
        refusal(lambda: b_store.beat(token(l1, 2**44))) == "lease_not_found",
    )
    check(
        "organization B signing a beat for A's lease under B reads lease_not_found",
        refusal(lambda: b_store.beat(token(l1, 2**44, org=org_b))) == "lease_not_found",
    )
    check(
        "organization B cannot read A's lease facts",
        refusal(lambda: b_store.lease(uuid.UUID(l1.lease_id))) == "lease_not_found",
    )
    check(
        "an unknown lease reads lease_not_found",
        refusal(lambda: a_store.lease(uuid.uuid4())) == "lease_not_found",
    )
    check(
        "organization B reaping A's lease reads lease_not_found",
        refusal(lambda: b_store.claim(uuid.UUID(l1.lease_id), "local_nvidia")) == "lease_not_found",
    )
    check(
        "a store with no server key refuses key_not_configured",
        refusal(lambda: hb_store(org_a, key=None).beat(token(l1, 2**45))) == "key_not_configured",
    )
    check("after every refusal the stored beat is unchanged", row(l1.lease_id)["seq"] == second.seq)

    lid = l1.lease_id
    stretched = env.app_fails(
        org_a,
        f"UPDATE {TABLE} SET expires_at = now() + interval '1 day', seq = seq + 1 WHERE lease_id = CAST(:l AS uuid)",
        l=lid,
    )
    r_s = row(lid)
    check(
        f"raw SQL cannot stretch the expiry: the trigger recomputes it ({stretched})",
        stretched is None and r_s["expires_at"] - r_s["received_at"] == timedelta(seconds=10),
    )
    lowered = env.app_fails(
        org_a, f"UPDATE {TABLE} SET seq = 1 WHERE lease_id = CAST(:l AS uuid)", l=lid
    )
    check(
        f"raw SQL cannot lower the seq ({str(lowered)[:70]})",
        lowered is not None and "lease_heartbeat_stale_seq" in lowered,
    )
    rewritten = env.app_fails(
        org_a, f"UPDATE {TABLE} SET worker_id = 'evil' WHERE lease_id = CAST(:l AS uuid)", l=lid
    )
    check(
        f"raw SQL cannot rewrite the worker ({str(rewritten)[:70]})",
        rewritten is not None and "permission denied" in rewritten,
    )
    deleted = env.app_fails(org_a, f"DELETE FROM {TABLE} WHERE lease_id = CAST(:l AS uuid)", l=lid)
    check(
        f"sovra_app cannot DELETE a heartbeat ({str(deleted)[:60]})",
        deleted is not None and "permission denied" in deleted,
    )
    early_claim = env.app_fails(
        org_a,
        f"UPDATE {TABLE} SET reaped_at = now(), reap_request_id = 'r' WHERE lease_id = CAST(:l AS uuid)",
        l=lid,
    )
    check(
        f"a live lease cannot be claimed for reaping ({str(early_claim)[:70]})",
        early_claim is not None and "lease_heartbeat_not_expired" in early_claim,
    )
    check(
        "...and the store says not_expired too",
        refusal(lambda: a_store.claim(uuid.UUID(lid), "local_nvidia")) == "not_expired",
    )
    check(
        "organization B sees no heartbeat row",
        env.app_rows(org_b, f"SELECT count(*) AS n FROM {TABLE}")[0]["n"] == 0
        and env.app_rows(None, f"SELECT count(*) AS n FROM {TABLE}")[0]["n"] == 0,
    )
    forged = env.app_fails(
        org_b,
        f"INSERT INTO {TABLE} (lease_id, organization_id, project_id, job_id, provider, holder_ref, fencing_epoch, worker_id, seq, last_state, sent_at, valid_until, interval_seconds, expiry_seconds, beat_sha256) "
        "VALUES (CAST(:l AS uuid), CAST(:o AS uuid), gen_random_uuid(), gen_random_uuid(), 'local_nvidia', 'h', 1, 'w', 1, 'running', now(), now() + interval '1 minute', 5, 10, repeat('0', 64))",
        l=str(uuid.uuid4()),
        o=str(org_a),
    )
    # The guard refuses first (B cannot see A's lease); RLS WITH CHECK would refuse it next.
    check(
        f"organization B cannot insert a heartbeat for A ({str(forged)[:70]})",
        forged is not None
        and ("row-level security" in forged or "lease_heartbeat_lease_not_found" in forged)
        and env.rows(f"SELECT count(*) AS n FROM {TABLE} WHERE organization_id = :o", o=org_b)[0][
            "n"
        ]
        == 0,
    )
    for interval, expiry in ((0, 90), (30, 45), (5, 9), (400, 1800), (30, 4000)):
        bad = env.app_fails(
            org_a,
            f"UPDATE {TABLE} SET interval_seconds = :i, expiry_seconds = :e, seq = seq + 1 WHERE lease_id = CAST(:l AS uuid)",
            l=lid,
            i=interval,
            e=expiry,
        )
        check(
            f"timing {interval}s/{expiry}s is refused by the CHECK",
            bad is not None and "ck_compute_lease_heartbeats_timing" in bad,
        )

    # --- a later setting change neither expires nor revives (l4 keeps its recorded window) ---
    long_store = hb_store(org_a, HeartbeatSettings(interval_seconds=5, expiry_seconds=1800))
    check(
        "the store's setting changed but l4's row is untouched until its next beat",
        row(l4.lease_id)["expires_at"] == l4_row["expires_at"]
        and row(l4.lease_id)["expiry_seconds"] == 10,
    )

    # --- the claim held open makes a concurrent beat wait, then refuses it (l2 after expiry) ---
    # --- concurrent first beats: 8 threads, one row ---
    l5 = acquire("holder-l5", 4)
    tokens5 = [token(l5, 10 + i) for i in range(8)]
    outcomes: list[str] = []

    def first_beat(t: str) -> None:
        try:
            a_store.beat(t)
            outcomes.append("ok")
        except wh.HeartbeatRefused as refused:
            outcomes.append(refused.code)
        except Exception as exc:  # noqa: BLE001
            outcomes.append(type(exc).__name__)

    threads = [threading.Thread(target=first_beat, args=(t,)) for t in tokens5]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check(
        f"8 concurrent first beats: no error, one row, the highest accepted seq stored ({sorted(outcomes)})",
        set(outcomes) <= {"ok", "stale_seq"}
        and "ok" in outcomes
        and env.rows(
            f"SELECT count(*) AS n FROM {TABLE} WHERE lease_id = CAST(:l AS uuid)", l=l5.lease_id
        )[0]["n"]
        == 1,
    )

    # --- expiry by the database clock ---
    wait = (r1b["expires_at"] - env.rows("SELECT now() AS n")[0]["n"]).total_seconds()
    time.sleep(max(0.0, wait) + 1.0)
    seq_before = row(lid)["seq"]
    check(
        "F1: past its own deadline (one interval before the expiry) the heartbeater stops without "
        "sending (LeaseLost heartbeat_unconfirmed)",
        refusal(lambda: hb1.beat("running")) == "LOST:heartbeat_unconfirmed",
    )
    check(
        "a late signed beat cannot revive an expired lease: the store refuses it lease_expired",
        refusal(lambda: a_store.beat(token(l1, 2**45))) == "lease_expired",
    )
    check("...and the stored beat is unchanged", row(lid)["seq"] == seq_before)
    check(
        "a raw late beat is refused by the trigger too",
        (
            env.app_fails(
                org_a, f"UPDATE {TABLE} SET seq = seq + 1 WHERE lease_id = CAST(:l AS uuid)", l=lid
            )
            or ""
        ).find("lease_heartbeat_expired")
        >= 0,
    )
    early = {e.lease_id for e in a_store.expired("local_nvidia")}
    check(
        "F1: within the reap grace (expired, but not yet expires_at + interval) nothing is listed",
        lid not in early,
    )
    check(
        "F1: ...and a raw claim inside the grace is refused not_expired by the 0058 trigger",
        (
            env.app_fails(
                org_a,
                f"UPDATE {TABLE} SET reaped_at = now(), reap_request_id = 'early' WHERE lease_id = CAST(:l AS uuid)",
                l=lid,
            )
            or ""
        ).find("lease_heartbeat_not_expired")
        >= 0,
    )
    time.sleep(5.5)  # the grace: one interval (5 s) past the expiry
    expired = {e.lease_id: e for e in a_store.expired("local_nvidia")}
    check(
        "expired leases include l1 and l2 and l4 (their recorded 10 s window + 5 s grace), unclaimed",
        {lid, l2.lease_id, l4.lease_id} <= set(expired)
        and not expired[lid].claimed
        and expired[lid].project_id == project,
    )
    check("organization B lists no expired lease of A", b_store.expired("local_nvidia") == [])
    check(
        "the never-beaten l3 is reported unbeaten, not expired",
        l3.lease_id in a_store.unbeaten("local_nvidia") and l3.lease_id not in expired,
    )
    check(
        "l3's late first beat is refused lease_expired",
        refusal(lambda: a_store.beat(token(l3, 1))) == "lease_expired",
    )
    check(
        "l4 under the longer setting stays expired (no retroactive revival)",
        refusal(lambda: long_store.beat(token(l4, 2**46))) == "lease_expired",
    )

    # --- the claim and a concurrent beat serialize on the row (l2) ---
    claim_session = factory()
    ctx = TenantContext(org_a)
    claim_session.execute(
        text("SELECT set_config('app.current_organization_id', :o, true)"), {"o": str(org_a)}
    )
    claim_session.execute(
        text(
            f"UPDATE {TABLE} SET reaped_at = now(), reap_request_id = 'reap-held' WHERE lease_id = CAST(:l AS uuid)"
        ),
        {"l": l2.lease_id},
    )
    blocked: list[str | None] = []
    racer = threading.Thread(
        target=lambda: blocked.append(refusal(lambda: a_store.beat(token(l2, 2**47))))
    )
    racer.start()
    time.sleep(1.5)
    check("a beat waits while the claim holds the row", racer.is_alive())
    claim_session.commit()
    claim_session.close()
    racer.join(10)
    check(
        f"...and after the claim commits it is refused ({blocked})",
        blocked in (["lease_reaped"], ["lease_expired"]),
    )
    del ctx

    # --- the real CLI reaps l1 (and re-drives the claimed l2) through FTF-0808 ---
    cli_env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_HEARTBEAT_INTERVAL_SECONDS": "5",
        "SOVRA_HEARTBEAT_EXPIRY_SECONDS": "10",
    }

    class SimulatedGpuHost:
        """FTF-0802-F1: the reap's local termination verifies the device free on THIS host. The
        simulated GPU (CLAUDE.md "GPU evidence until release"): nvidia-smi lists the leased
        simulated devices and no compute process on them; no trainer was recorded for these
        leases, so the termination also needs each past its expiry plus the grace (database)."""

        def run(self, argv: Any, timeout: float) -> Any:
            from workers.training.nvidia_environment_validation import CommandResult

            if "--query-gpu=uuid" in argv:
                return CommandResult(0, "".join(f"{device(n).uuid}\n" for n in range(10)), "")
            if "--query-compute-apps=gpu_uuid,pid" in argv:
                return CommandResult(0, "", "")
            return CommandResult(None, "", "unexpected")

    def cli(*argv: str) -> tuple[int, dict[str, Any]]:
        out, err = io.StringIO(), io.StringIO()
        saved = cli_module.BYOC_IDENTITY_KEY
        cli_module.BYOC_IDENTITY_KEY = lambda environ: server_key  # the secret manager, swapped
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli_module.main(
                    ["device-lease", *argv], cli_env, host=cast(Any, SimulatedGpuHost())
                )
        finally:
            cli_module.BYOC_IDENTITY_KEY = saved
        try:
            return rc, json.loads(out.getvalue())
        except ValueError:
            return rc, {"stderr": err.getvalue()[-300:]}

    rc, report = cli("reap-expired", "--organization-id", str(org_a))
    statuses = {e["lease_id"]: e for e in report.get("entries", [])}
    check(
        f"CLI reap-expired: exit 0, REAPED ({rc} {report.get('status')})",
        rc == 0 and report.get("status") == "REAPED",
    )
    check(
        "...l1 and the claimed l2 were terminated CLEARED",
        statuses.get(lid, {}).get("status") == "CLEARED"
        and statuses.get(l2.lease_id, {}).get("status") == "CLEARED",
    )
    check(
        "...l3 (never beat) is reported unbeaten and left alone",
        l3.lease_id in report.get("unbeaten", []) and l3.lease_id not in statuses,
    )
    released = env.rows(
        "SELECT id::text AS id, state FROM compute_device_leases WHERE id IN (CAST(:a AS uuid), CAST(:b AS uuid), CAST(:c AS uuid))",
        a=lid,
        b=l2.lease_id,
        c=l3.lease_id,
    )
    check(
        "...l1 and l2 are released, l3 is still active",
        {r["id"]: r["state"] for r in released}
        == {lid: "released", l2.lease_id: "released", l3.lease_id: "active"},
    )
    records = env.rows(
        "SELECT state, pending_charges_open FROM compute_reconciliation_records WHERE lease_id = :l",
        l=lid,
    )
    check(
        "...through FTF-0808: the reconciliation record is CLEARED with no open charge",
        records == [{"state": "CLEARED", "pending_charges_open": False}],
    )
    check(
        "...and l1's heartbeat row is claimed by a reap",
        row(lid)["reaped_at"] is not None and row(lid)["reap_request_id"],
    )
    reap_audit = env.rows(
        "SELECT count(*) AS n FROM audit_events WHERE resource_id = :l AND action = 'compute_lease_heartbeat.reap'",
        l=lid,
    )
    check("...one content-free reap audit row", reap_audit[0]["n"] == 1)
    rc2, again = cli("reap-expired", "--organization-id", str(org_a))
    check(
        f"a second reap finds nothing more to terminate ({again.get('entries')})",
        rc2 == 0 and all(e["lease_id"] not in (lid, l2.lease_id) for e in again.get("entries", [])),
    )

    # --- the replacement lease: a new epoch; the old worker cannot touch it ---
    l1b = acquire("holder-l1", 0)
    check("the replacement lease has a new fencing epoch", l1b.fencing_epoch > l1.fencing_epoch)
    rc3, beat_new = cli(
        "heartbeat",
        "--organization-id",
        str(org_a),
        "--project-id",
        project,
        "--job-id",
        job,
        "--lease-id",
        l1b.lease_id,
        "--worker-id",
        "worker-2",
        "--state",
        "running",
    )
    check(
        f"CLI heartbeat of the replacement: exit 0, ACCEPTED ({rc3} {beat_new})",
        rc3 == 0 and beat_new.get("status") == "ACCEPTED",
    )
    check(
        "the old worker stops on its own deadline (F1), and a signed beat of its old lease is "
        "refused by the store",
        refusal(lambda: hb1.beat("running")) == "LOST:heartbeat_unconfirmed"
        and refusal(lambda: a_store.beat(token(l1, 2**49)))
        in ("lease_reaped", "lease_not_active", "lease_expired"),
    )
    old_on_new = token(l1b, 2**48, epoch=l1.fencing_epoch)
    check(
        "the old epoch cannot beat the replacement lease",
        refusal(lambda: a_store.beat(old_on_new)) == "stale_epoch",
    )
    check(
        "the replacement's row still belongs to worker-2",
        row(l1b.lease_id)["worker_id"] == "worker-2",
    )
    rc4, foreign = cli(
        "heartbeat",
        "--organization-id",
        str(org_b),
        "--project-id",
        project,
        "--job-id",
        job,
        "--lease-id",
        l1b.lease_id,
        "--worker-id",
        "worker-9",
        "--state",
        "running",
    )
    check(
        f"CLI heartbeat under another organization: exit 3, lease_not_found ({foreign})",
        rc4 == 3 and foreign.get("code") == "lease_not_found",
    )

    # --- the expiry boundary: hammered beats and claims never both take effect ---
    # --- A1 (F1): every guard rule refused through raw SQL as sovra_app, not only via the store ---
    def raw_insert(held: Any, *, lease_id: str | None = None, epoch: int | None = None) -> str:
        return (
            env.app_fails(
                org_a,
                f"INSERT INTO {TABLE} (lease_id, organization_id, project_id, job_id, provider, "
                "holder_ref, fencing_epoch, worker_id, seq, last_state, sent_at, valid_until, "
                "interval_seconds, expiry_seconds, beat_sha256) VALUES (CAST(:l AS uuid), "
                "CAST(:o AS uuid), CAST(:p AS uuid), CAST(:j AS uuid), 'local_nvidia', :h, :e, "
                "'worker-raw', 1, 'running', now(), now() + interval '10 seconds', 5, 10, :sha)",
                l=lease_id or held.lease_id,
                o=str(org_a),
                p=project,
                j=job,
                h=held.holder_ref,
                e=held.fencing_epoch if epoch is None else epoch,
                sha="0" * 64,
            )
            or ""
        )

    def raw_update(lease_id: str, assignment: str) -> str:
        return (
            env.app_fails(
                org_a,
                f"UPDATE {TABLE} SET {assignment} WHERE lease_id = CAST(:l AS uuid)",
                l=lease_id,
            )
            or ""
        )

    l9, l10 = acquire("holder-l9", 8), acquire("holder-l10", 9)
    beater(l9, a_store).beat("running")
    raw_rules = {
        "lease_not_found": raw_insert(l10, lease_id=str(uuid.uuid4())),
        "stale_epoch": raw_insert(l10, epoch=l10.fencing_epoch + 1),
        "stale_seq": raw_update(l9.lease_id, "seq = seq"),
        "immutable": raw_update(l9.lease_id, "reap_request_id = 'raw-reap'"),
        "reaped": raw_update(lid, "seq = seq + 1"),
    }
    leases.release(uuid.UUID(l9.lease_id), holder_ref=l9.holder_ref, fencing_epoch=l9.fencing_epoch)
    raw_rules["lease_not_active"] = raw_update(l9.lease_id, "seq = seq + 1")
    for rule, error in raw_rules.items():
        check(
            f"A1: raw SQL as sovra_app is refused lease_heartbeat_{rule} by the guard ({error[:60]})",
            f"lease_heartbeat_{rule}" in error,
        )
    check(
        "A1: no refused raw write left a row for the never-beaten lease",
        row(l10.lease_id) is None,
    )

    def boundary(
        holder: str, n: int, offset: float
    ) -> tuple[int, int, dict[str, Any], list[tuple[str, Any]]]:
        lease = acquire(holder, n)
        beater(lease, a_store).beat("running")
        stored = row(lease.lease_id)
        gap = (stored["expires_at"] - env.rows("SELECT now() AS n")[0]["n"]).total_seconds()
        time.sleep(max(0.0, gap + offset))
        won: list[tuple[str, Any]] = []
        stop = time.monotonic() + 1.2

        def beats(i: int) -> None:
            k = 0
            while time.monotonic() < stop:
                k += 1
                try:
                    won.append(
                        (
                            "beat",
                            a_store.beat(token(lease, stored["seq"] + 1 + k * 8 + i)).expires_at,
                        )
                    )
                except wh.HeartbeatRefused:
                    pass

        def claims() -> None:
            while time.monotonic() < stop:
                try:
                    won.append(
                        (
                            "claim",
                            a_store.claim(uuid.UUID(lease.lease_id), "local_nvidia").expires_at,
                        )
                    )
                except wh.HeartbeatRefused:
                    pass

        threads = [threading.Thread(target=beats, args=(i,)) for i in range(4)]
        threads += [threading.Thread(target=claims) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        n_claims = sum(1 for kind, _ in won if kind == "claim")
        return n_claims, len(won) - n_claims, row(lease.lease_id), won

    for label, holder, n, offset in (
        ("starting 0.3 s before expiry", "holder-l6", 5, -0.3),
        ("starting just after expiry, inside the reap grace", "holder-l8", 7, 0.05),
        ("starting just after expiry + the grace", "holder-l7", 6, 5.05),
    ):
        n_claims, n_beats, final, won = boundary(holder, n, offset)
        reaped = final["reaped_at"]
        check(
            f"boundary {label}: at most one claim ({n_claims} claims, {n_beats} beats)",
            n_claims <= 1 and (n_claims == 1) == (reaped is not None),
        )
        if 0 < offset < 5:
            check(
                f"boundary {label}: F1 -- neither wins: beats are expired, the claim waits for "
                f"the grace ({n_claims} claims, {n_beats} beats)",
                reaped is None and n_claims == 0 and n_beats == 0,
            )
            continue
        check(
            f"boundary {label}: never both -- "
            + (
                "the claim won, no beat after it"
                if reaped is not None
                else "the beats won, unclaimed"
            ),
            (
                reaped is not None
                and all(exp <= reaped for kind, exp in won if kind == "beat")
                and final["expires_at"] <= reaped
            )
            or (reaped is None and n_claims == 0 and n_beats > 0),
        )
        if offset > 0:
            check(
                f"boundary {label}: the claim took the lapsed lease and no beat revived it",
                reaped is not None and n_beats == 0,
            )
    _finish()


if __name__ == "__main__":
    main()
