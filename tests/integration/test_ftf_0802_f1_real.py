# ruff: noqa: E501
"""FTF-0802-F1 real proof: lease fencing from the sequence only, the local trainer's recorded
identity, the reap grace, release bound to holder + epoch, and the certifier's orphaned-trainer
repro end to end -- on PostgreSQL 16 as the restricted `sovra_app` role (migration
`0058_lease_fencing_and_trainers`) and the real supervisor (`_run_child` under `trainer_guard.py`).

- M: one head, pinned chain 0056 -> 0057 -> 0058; `downgrade 0057_unbeaten_lease_claims` restores
  0057's guard function byte for byte (pg_proc.prosrc against the 0057 module's GUARD_0057), drops
  the trainer table and the epoch trigger and gives back the table-wide INSERT; upgrade again.
- B2: `sovra_app` naming `fencing_epoch` in an INSERT is a permission error; without it the epoch
  is larger than every lease before it; the owner naming one is overwritten by the trigger; RLS on
  the lease table unchanged.
- T: `compute_lease_trainers` is RLS ENABLED + FORCED with `tenant_isolation`, SELECT + INSERT only;
  `record_trainer` accepted only for an active local lease at its holder and epoch (`recorded_at`
  by the database), refused typed otherwise; another organization reads nothing; raw UPDATE and
  DELETE are denied.
- G: a beat row is claimable (store, trigger, listing, `lease_reap_due`) only one interval past its
  expiry; a never-beat lease only past acquired_at + expiry + interval.
- B3: `release_device_lease` / `release_job_lease` bound to holder + epoch.
- R: a worker process acquires a (simulated-GPU) lease, beats through the real supervisor, records
  its trainer group and runs `sh` (trainer) + `sleep` (grandchild). R1: SIGKILL of the worker kills
  the group (parent-death guard). R2: worker AND guard SIGKILLed -- the trainer survives orphaned;
  the real CLI `device-lease reap-expired` (scripted nvidia-smi, CLAUDE.md "GPU evidence until
  release") releases nothing before expiry + grace, then kills and verifies the group gone and
  only then releases; the device is acquirable again at a larger epoch. R3: the device is not on
  this host -- the lease stays held, RECONCILIATION_REQUIRED, charge open. R4: the local
  `device-lease terminate` refuses a stale epoch and a wrong holder.

Needs SOVRA_DATABASE_URL (the migration role) and SOVRA_APP_DB_PASSWORD. Run as CI does:
`uv run python3 tests/integration/test_ftf_0802_f1_real.py`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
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


p2 = _load("ftf0803p2_real_for_0802f1", "tests/integration/test_ftf_0803_p2_device_leases.py")
MIG_0057 = _load("_f1_0057", "apps/api/alembic/versions/0057_unbeaten_lease_claims.py")
MIG_0058 = _load("_f1_0058", "apps/api/alembic/versions/0058_lease_fencing_and_trainers.py")

from packages.component_contracts.lease_heartbeat import derive_lease_key  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402
from workers.training import __main__ as cli  # noqa: E402
from workers.training import local_nvidia_provider as lp  # noqa: E402
from workers.training import process_identity as pi  # noqa: E402
from workers.training import worker_heartbeat as wh  # noqa: E402
from workers.training.adapters.axolotl_adapter import supervisor  # noqa: E402
from workers.training.device_lease_binding import SqlJobLeaseStore, SqlLeaseStore  # noqa: E402
from workers.training.heartbeat_binding import SqlHeartbeatStore, SqlTrainerFacts  # noqa: E402
from workers.training.nvidia_environment_validation import CommandResult  # noqa: E402

from app.auth.organization_workspace_schema import Organization  # noqa: E402
from app.compute.device_lease_store import (  # noqa: E402
    DeviceLeaseActor,
    DeviceLeaseError,
    release_device_lease,
    release_job_lease,
)
from app.compute.lease_heartbeat_store import HeartbeatSettings  # noqa: E402
from app.compute.lease_trainer_store import (  # noqa: E402
    LeaseTrainerError,
    record_trainer,
    trainers_for,
)
from app.compute.unbeaten_claim_store import UnbeatenClaimError, claim_unbeaten  # noqa: E402
from app.db.tenant_context import TenantContext, tenant_scoped_session_for  # noqa: E402

TASK = "FTF-0802-F1"
REVISION = "0058_lease_fencing_and_trainers"
PARENT = "0057_unbeaten_lease_claims"
GRANDPARENT = "0056_compute_lease_heartbeats"
LEASES = "compute_device_leases"
TRAINERS = "compute_lease_trainers"
BEATS = "compute_lease_heartbeats"
GUARD_FN = "compute_lease_heartbeats_guard"
EPOCH_TRIGGER = "compute_device_leases_epoch"
FORGED_EPOCH = 9223372036854775000
# G: the settings the grace is proven at.
FAST = HeartbeatSettings(interval_seconds=5, expiry_seconds=10)
# R: the supervised worker's settings, the smallest the server allows (expiry = 2 x interval),
# exercised on purpose: it was the self-kill case. The supervisor's deadline (last confirmed send +
# expiry - interval) is then exactly one beat period after a beat, and before the fix in 8fe341dcd
# `_wait` woke AT that deadline, so every supervised run ended `lease_lost` after its first
# interval. R1-1b proves the supervisor now keeps beating at this setting.
R_SETTINGS = HeartbeatSettings(interval_seconds=5, expiry_seconds=10)
GUARD_GRACE = float(supervisor.GUARD_GRACE_SECONDS)
ACTOR = DeviceLeaseActor("worker", "training-worker", "req-f1")
DEAD_STATES = frozenset({"Z", "X", "x"})
FAILURES: list[str] = []
CHECKS = [0]


def check(cid: str, description: str, ok: object) -> None:
    CHECKS[0] += 1
    passed = bool(ok)
    print(f"[{'PASS' if passed else 'FAIL'}] {cid}: {description}")
    if not passed:
        FAILURES.append(f"FAIL [{TASK} {cid}] {description}")


def _finish() -> None:
    if FAILURES:
        print(
            f"{TASK} lease fencing, trainer and reap real proof: {len(FAILURES)} of {CHECKS[0]} failed"
        )
        for failure in FAILURES:
            print(f"  {failure}")
        sys.exit(1)
    print(f"{TASK} lease fencing, trainer and reap real proof: all {CHECKS[0]} checks passed")
    sys.exit(0)


def code_of(fn: Callable[[], object]) -> str | None:
    """The typed refusal code of `fn`, or None when it was accepted."""
    try:
        fn()
    except (DeviceLeaseError, LeaseTrainerError, UnbeatenClaimError) as refused:
        return refused.code
    except wh.HeartbeatRefused as refused:
        return refused.code
    except lp.LeaseStoreRefused as refused:
        return refused.code
    return None


def wait_for(predicate: Callable[[], object], seconds: float, step: float = 0.1) -> bool:
    """Bounded poll: True as soon as `predicate()` holds, False after `seconds`."""
    until = time.monotonic() + seconds
    while True:
        if predicate():
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(step)


def alive(pid: int, ticks: int) -> bool:
    """The process (pid AND start ticks, so a reused pid never counts) exists and is not a zombie."""
    stat = pi.read_stat(pid)
    return stat is not None and stat.start_ticks == ticks and stat.state not in DEAD_STATES


# --- the worker process (R) -----------------------------------------------------------------------

WORKER_SOURCE = r"""
import json, os, sys, time, uuid
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.component_contracts.lease_heartbeat import derive_lease_key
from app.compute.lease_heartbeat_store import HeartbeatSettings
from workers.training import local_nvidia_provider as lp
from workers.training import worker_heartbeat as wh
from workers.training.adapters.axolotl_adapter import supervisor
from workers.training.device_lease_binding import SqlLeaseStore
from workers.training.heartbeat_binding import STORE_CONNECT_ARGS, SqlHeartbeatStore, SqlTrainerFacts

work = Path(os.environ["F1_WORK"])
org = uuid.UUID(os.environ["F1_ORG"])
settings = HeartbeatSettings(
    interval_seconds=int(os.environ["F1_INTERVAL"]), expiry_seconds=int(os.environ["F1_EXPIRY"])
)
factory = sessionmaker(bind=create_engine(os.environ["F1_APP_URL"], connect_args=STORE_CONNECT_ARGS))
server_key = bytes.fromhex(os.environ["F1_KEY"])
device = lp.InventoryDevice(
    0, "SIMULATED GPU (FTF-0802-F1)", os.environ["F1_DEVICE"], "535", 80 << 30, 79 << 30, (8, 0), True
)
granted = time.monotonic()
held, _ = SqlLeaseStore(
    factory, org, request_id="req-f1-worker", first_beat_seconds=settings.expiry_seconds
).acquire(
    os.environ["F1_HOLDER"], 10 << 30, (device,)
)
lease_uuid = uuid.UUID(held.lease_id)
binding = wh.LeaseBinding(
    organization_id=str(org),
    project_id=os.environ["F1_PROJECT"],
    job_id=os.environ["F1_JOB"],
    lease_id=held.lease_id,
    provider="local_nvidia",
    holder_ref=held.holder_ref,
    fencing_epoch=held.fencing_epoch,
    worker_id="worker-f1",
)
store = SqlHeartbeatStore(factory, org, settings=settings, server_key=server_key, request_id="req-f1-worker")
hb = wh.Heartbeater(
    binding,
    derive_lease_key(server_key, org, lease_uuid, held.fencing_epoch),
    store,
    interval_seconds=settings.interval_seconds,
    expiry_seconds=settings.expiry_seconds,
    granted_at=granted,
)
facts = SqlTrainerFacts(factory, org, settings=settings, request_id="req-f1-worker")
info = {"lease_id": held.lease_id, "holder_ref": held.holder_ref, "fencing_epoch": held.fencing_epoch}
(work / "LEASE.tmp").write_text(json.dumps(info))
os.replace(work / "LEASE.tmp", work / "LEASE")
print("first beat", hb.beat("starting"), flush=True)
with wh.beating(
    hb,
    "running",
    record_trainer=facts.recorder(lease_uuid, holder_ref=held.holder_ref, fencing_epoch=held.fencing_epoch),
):
    code, seconds = supervisor._run_child(
        ["sh", "-c", "sleep 600 & echo $! > GRANDPID; echo $$ > TRAINERPID; wait"],
        environment={"PATH": os.environ["PATH"]},
        cwd=work,
        log_path=work / "trainer.log",
        seconds=900,
    )
print("trainer exited", code, seconds, flush=True)
"""


class ScriptedHost:
    """Simulated nvidia-smi (CLAUDE.md "GPU evidence until release"): `--query-gpu=uuid` lists
    `devices`; `--query-compute-apps` lists `<device>, <pid>` for each watched process while it
    is alive (read from /proc, so it is the real process's fate the probe reports)."""

    def __init__(self, devices: Sequence[str], apps: Sequence[tuple[str, int, int]]) -> None:
        self.devices = list(devices)
        self.apps = list(apps)
        self.calls: list[tuple[str, float, bool]] = []

    def run(self, argv: Sequence[str], timeout: float) -> CommandResult:
        del timeout
        args = tuple(argv)
        if args[:2] == ("nvidia-smi", "--query-gpu=uuid"):
            self.calls.append(("query-gpu", time.time(), True))
            return CommandResult(0, "".join(f"{d}\n" for d in self.devices), "")
        if args[:2] == ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid"):
            rows = [f"{dev}, {pid}\n" for dev, pid, ticks in self.apps if alive(pid, ticks)]
            self.calls.append(("query-compute-apps", time.time(), bool(rows)))
            return CommandResult(0, "".join(rows), "")
        if args[:2] == ("nvidia-smi", "--query-compute-apps=gpu_uuid"):
            # FTF-0809-P3's GPU check: the devices live compute processes run on (UUIDs only).
            rows = sorted({f"{dev}\n" for dev, pid, ticks in self.apps if alive(pid, ticks)})
            self.calls.append(("query-gpu-processes", time.time(), bool(rows)))
            return CommandResult(0, "".join(rows), "")
        self.calls.append((" ".join(args), time.time(), False))
        return CommandResult(None, "", f"{args[0]} not scripted")

    def system(self) -> str:
        return "Linux"

    def read_text(self, path: str) -> str | None:
        return None

    def exists(self, path: str) -> bool:
        return False

    def list_dir(self, path: str) -> list[str]:
        return []

    def is_dir(self, path: str) -> bool:
        return False

    def free_bytes(self, path: str) -> int:
        return 0

    def write_probe_file(self, directory: str) -> None:
        raise OSError("not scripted")


def chain_has_one_head_with(
    heads: Sequence[str], ancestors_of: Callable[[str], set[str] | None], revision: str
) -> bool:
    """The rule M2 pins: exactly one head, and `revision` is that head or one of its ancestors."""
    if len(heads) != 1:
        return False
    return revision in (ancestors_of(heads[0]) or set())


def revision_on_single_head_chain(revision: str) -> bool:
    """The rule over the real migration directory (the heads and the history come from alembic)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "alembic"))
    script = ScriptDirectory.from_config(config)
    return chain_has_one_head_with(
        script.get_heads(),
        lambda head: {r.revision for r in script.iterate_revisions(head, "base")},
        revision,
    )


def main() -> None:
    migration_url = p2._required_env("SOVRA_DATABASE_URL")
    app_password = p2._required_env("SOVRA_APP_DB_PASSWORD")

    # ============================== M: the migration chain ==============================
    done = p2._alembic(["upgrade", "head"], migration_url)
    check("M1", f"alembic upgrade head\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    # A later migration may follow 0058 (2026-12-03: 0059 did): what is pinned is that the chain
    # has exactly ONE head and that 0058 is on it, never that 0058 is the newest revision.
    heads = p2._alembic(["heads"], migration_url).stdout.split()
    check(
        "M2",
        f"exactly one head and {REVISION} is on its chain ({heads})",
        len(heads) == 2 and heads[1] == "(head)" and revision_on_single_head_chain(REVISION),
    )
    _ancestors = {"B": {"B", "A"}, "C": {"C", "B", "A"}, "X": {"X", "A"}}
    for m2_case, m2_heads, m2_expected in (
        ("equal to the head", ["B"], True),
        ("an ancestor of a later head", ["C"], True),
        ("two heads", ["B", "X"], False),
        ("absent from the head's chain", ["X"], False),
        ("no head at all", [], False),
    ):
        check(
            f"M2-{m2_case}",
            f"the M2 rule says {m2_expected} for 0058 {m2_case}",
            chain_has_one_head_with(m2_heads, _ancestors.get, "B") is m2_expected,
        )
    chain = p2._alembic(["history", "-r", f"{GRANDPARENT}:{REVISION}"], migration_url).stdout
    check(
        "M3",
        f"the pinned chain {GRANDPARENT} -> {PARENT} -> {REVISION}",
        f"{PARENT} -> {REVISION}" in chain
        and f"{GRANDPARENT} -> {PARENT}" in chain
        and (MIG_0058.revision, MIG_0058.down_revision) == (REVISION, PARENT)
        and (MIG_0057.revision, MIG_0057.down_revision) == (PARENT, GRANDPARENT),
    )
    if FAILURES:
        _finish()
    owner = create_engine(migration_url)
    app_url = p2._app_role_url(migration_url, app_password)
    factory = sessionmaker(bind=create_engine(app_url, pool_size=8, max_overflow=8))
    env = p2.Env(owner, factory)

    def prosrc() -> str | None:
        found = env.rows("SELECT prosrc FROM pg_proc WHERE proname = :f", f=GUARD_FN)
        return found[0]["prosrc"] if len(found) == 1 else None

    def epoch_trigger() -> list[str]:
        return [
            r["tgname"]
            for r in env.rows(
                "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:t AS regclass) AND tgname = :n",
                t=LEASES,
                n=EPOCH_TRIGGER,
            )
        ]

    def trainer_table() -> bool:
        return env.rows("SELECT to_regclass(:t) IS NOT NULL AS ok", t=TRAINERS)[0]["ok"]

    def app_insert_leases() -> bool:
        return env.rows("SELECT has_table_privilege('sovra_app', :t, 'INSERT') AS ok", t=LEASES)[0][
            "ok"
        ]

    body_0057 = MIG_0057.GUARD_0057.split("$$")
    body_0058 = MIG_0058.GUARD_0058.split("$$")
    check(
        "M4",
        "at head the guard function is 0058's body exactly (and it differs from 0057's)",
        len(body_0058) == 3 and prosrc() == body_0058[1] and body_0058[1] != body_0057[1],
    )
    check(
        "M5",
        "at head: the trainer table and the epoch trigger exist; sovra_app has no table-wide INSERT on the leases",
        trainer_table() and epoch_trigger() == [EPOCH_TRIGGER] and app_insert_leases() is False,
    )
    done = p2._alembic(["downgrade", PARENT], migration_url)
    check(
        "M6",
        f"alembic downgrade {PARENT} (by name)\n{done.stdout}\n{done.stderr}",
        done.returncode == 0,
    )
    check(
        "M7",
        "the downgrade restores 0057's guard function byte for byte (pg_proc.prosrc == GUARD_0057's body)",
        len(body_0057) == 3 and prosrc() == body_0057[1],
    )
    check(
        "M8",
        "the downgrade drops the trainer table, the epoch trigger and its function, and gives back the table-wide INSERT",
        not trainer_table()
        and epoch_trigger() == []
        and env.rows("SELECT count(*) AS n FROM pg_proc WHERE proname = :f", f=EPOCH_TRIGGER)[0][
            "n"
        ]
        == 0
        and app_insert_leases() is True,
    )
    done = p2._alembic(["upgrade", "head"], migration_url)
    check("M9", f"alembic upgrade head again\n{done.stdout}\n{done.stderr}", done.returncode == 0)
    check(
        "M10",
        "after the round trip: 0058's guard, the trainer table and the epoch trigger are back",
        prosrc() == body_0058[1] and trainer_table() and epoch_trigger() == [EPOCH_TRIGGER],
    )
    if FAILURES:
        _finish()

    suffix = uuid.uuid4().hex[:8]
    with Session(owner) as session:
        orgs = [
            Organization(name=f"F1 {tag} {suffix}", slug=f"f1-{tag}-{suffix}")
            for tag in ("a", "b", "r1", "r2", "r3", "s")
        ]
        session.add_all(orgs)
        session.commit()
        org_a, org_b, org_r1, org_r2, org_r3, org_s = (o.id for o in orgs)
    # Each lease's first-beat window is the acquiring worker's expiry (FAST), as in production.
    leases_a = SqlLeaseStore(
        factory, org_a, request_id="req-f1", first_beat_seconds=FAST.expiry_seconds
    )
    leases_b = SqlLeaseStore(
        factory, org_b, request_id="req-f1", first_beat_seconds=FAST.expiry_seconds
    )

    def device(uuid_text: str, n: int = 0) -> Any:
        return lp.InventoryDevice(
            n, "SIMULATED GPU (FTF-0802-F1)", uuid_text, "535", 80 << 30, 79 << 30, (8, 0), True
        )

    def acquire(store: SqlLeaseStore, holder: str, dev: str) -> Any:
        held, _ = store.acquire(holder, 10 << 30, (device(dev),))
        return held

    def in_tenant(org: uuid.UUID, work: Callable[[Any], Any]) -> Any:
        with tenant_scoped_session_for(factory, TenantContext(org)) as session:
            return work(session)

    def lease_row(lease_id: str) -> dict[str, Any]:
        return env.rows(f"SELECT * FROM {LEASES} WHERE id = CAST(:l AS uuid)", l=lease_id)[0]

    def db_now() -> datetime:
        return env.rows("SELECT now() AS n")[0]["n"]

    def sleep_until(target: datetime, margin: float = 1.0) -> None:
        """Sleep against the database clock (bounded: never more than 60 s)."""
        gap = (target - db_now()).total_seconds() + margin
        time.sleep(min(60.0, max(0.0, gap)))

    def dev_id(tag: str) -> str:
        return f"GPU-{uuid.uuid4()}-{tag}"[:64]

    # ============================== B2: the epoch only from the sequence ==============================
    b2_dev = dev_id("b2")
    insert_sql = (
        f"INSERT INTO {LEASES} (id, organization_id, provider, holder_ref, device_uuid, device_index, "
        "device_name, device_memory_total_bytes, min_vram_bytes, state, created_by{extra}) VALUES "
        "(CAST(:i AS uuid), CAST(:o AS uuid), 'local_nvidia', :h, :d, 0, 'SIMULATED GPU (FTF-0802-F1)', "
        "85899345920, 10737418240, 'active', 'f1-test'{value})"
    )
    named = env.app_fails(
        org_a,
        insert_sql.format(extra=", fencing_epoch", value=", :e"),
        i=str(uuid.uuid4()),
        o=str(org_a),
        h="b2-named",
        d=b2_dev,
        e=FORGED_EPOCH,
    )
    check(
        "B2-1",
        f"sovra_app naming fencing_epoch in an INSERT is refused: permission denied ({str(named)[:90]})",
        named is not None and "permission denied" in named,
    )
    check(
        "B2-2",
        "...and no lease carries the forged epoch",
        env.rows(f"SELECT count(*) AS n FROM {LEASES} WHERE fencing_epoch = :e", e=FORGED_EPOCH)[0][
            "n"
        ]
        == 0,
    )
    acquire(leases_a, "b2-earlier", dev_id("b2e"))  # at least one earlier lease
    max_before = env.rows(f"SELECT max(fencing_epoch) AS m FROM {LEASES}")[0]["m"]
    plain_id = str(uuid.uuid4())
    plain = env.app_fails(
        org_a,
        insert_sql.format(extra="", value=""),
        i=plain_id,
        o=str(org_a),
        h="b2-plain",
        d=b2_dev,
    )
    plain_epoch = lease_row(plain_id)["fencing_epoch"] if plain is None else None
    check(
        "B2-3",
        f"sovra_app's INSERT without an epoch is accepted and gets one larger than every existing lease's ({max_before} -> {plain_epoch}; {plain})",
        plain is None and isinstance(plain_epoch, int) and plain_epoch > max_before,
    )
    owner_id = str(uuid.uuid4())
    owner_err = env.owner_fails(
        insert_sql.format(extra=", fencing_epoch", value=", :e"),
        i=owner_id,
        o=str(org_b),
        h="b2-owner",
        d=dev_id("b2o"),
        e=FORGED_EPOCH,
    )
    owner_epoch = lease_row(owner_id)["fencing_epoch"] if owner_err is None else None
    check(
        "B2-4",
        f"the owner naming an epoch is overwritten by the trigger ({FORGED_EPOCH} -> {owner_epoch}; {owner_err})",
        owner_err is None
        and owner_epoch is not None
        and owner_epoch != FORGED_EPOCH
        and owner_epoch > plain_epoch,
    )
    flags = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=LEASES
    )[0]
    lease_policies = env.rows("SELECT policyname FROM pg_policies WHERE tablename = :t", t=LEASES)
    check(
        "B2-5",
        f"RLS on {LEASES} unchanged: ENABLED and FORCED, the tenant_isolation policy in place",
        flags == {"relrowsecurity": True, "relforcerowsecurity": True}
        and "tenant_isolation" in [p["policyname"] for p in lease_policies],
    )
    col = env.rows(
        "SELECT has_column_privilege('sovra_app', :t, 'fencing_epoch', 'INSERT') AS e, "
        "has_column_privilege('sovra_app', :t, 'holder_ref', 'INSERT') AS h",
        t=LEASES,
    )[0]
    check(
        "B2-6",
        "sovra_app: no INSERT on fencing_epoch, INSERT on the other columns",
        col == {"e": False, "h": True},
    )

    # ============================== T: compute_lease_trainers ==============================
    tflags = env.rows(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t", t=TRAINERS
    )
    tpol = env.rows(
        "SELECT policyname, qual, with_check FROM pg_policies WHERE tablename = :t", t=TRAINERS
    )
    check(
        "T1",
        f"{TRAINERS}: RLS ENABLED and FORCED; one tenant_isolation policy on the organization",
        tflags == [{"relrowsecurity": True, "relforcerowsecurity": True}]
        and len(tpol) == 1
        and tpol[0]["policyname"] == "tenant_isolation"
        and "app.current_organization_id" in tpol[0]["qual"]
        and "app.current_organization_id" in tpol[0]["with_check"],
    )
    for privilege, expected in (
        ("SELECT", True),
        ("INSERT", True),
        ("UPDATE", False),
        ("DELETE", False),
    ):
        got = env.rows(
            "SELECT has_table_privilege('sovra_app', :t, :p) AS ok", t=TRAINERS, p=privilege
        )
        check("T2", f"{TRAINERS}: sovra_app {privilege} is {expected}", got[0]["ok"] is expected)

    host_hash = hashlib.sha256(b"ftf-0802-f1-test-host").hexdigest()

    def ident(pgid: int, ticks: int = 7) -> pi.TrainerIdentity:
        return pi.TrainerIdentity(
            host_id=host_hash,
            boot_id=str(uuid.uuid4()),
            pgid=pgid,
            leader_pid=pgid,
            leader_start_ticks=ticks,
        )

    def record(org: uuid.UUID, lease_id: str, holder: str, epoch: int, identity: Any) -> Any:
        return in_tenant(
            org,
            lambda s: record_trainer(
                s,
                TenantContext(org),
                uuid.UUID(lease_id),
                holder_ref=holder,
                fencing_epoch=epoch,
                identity=identity,
                actor=ACTOR,
            ),
        )

    t_lease = acquire(leases_a, "t-holder", dev_id("t"))
    before = db_now()
    t_code = code_of(
        lambda: record(org_a, t_lease.lease_id, "t-holder", t_lease.fencing_epoch, ident(4242))
    )
    t_rows = env.rows(
        f"SELECT pgid, leader_pid, recorded_at FROM {TRAINERS} WHERE lease_id = CAST(:l AS uuid)",
        l=t_lease.lease_id,
    )
    check(
        "T3",
        f"record_trainer for an active local lease at its holder and epoch is accepted ({t_code})",
        t_code is None and len(t_rows) == 1 and t_rows[0]["pgid"] == 4242,
    )
    check(
        "T4",
        "...recorded_at is the database's clock",
        len(t_rows) == 1 and before <= t_rows[0]["recorded_at"] <= db_now(),
    )
    forged_at = env.app_fails(
        org_a,
        f"INSERT INTO {TRAINERS} (lease_id, organization_id, holder_ref, fencing_epoch, host_id, boot_id, pgid, leader_pid, leader_start_ticks, recorded_at) "
        "VALUES (CAST(:l AS uuid), CAST(:o AS uuid), :h, :e, :host, :boot, 4343, 4343, 9, TIMESTAMPTZ '2000-01-01 00:00:00+00')",
        l=t_lease.lease_id,
        o=str(org_a),
        h="t-holder",
        e=t_lease.fencing_epoch,
        host=host_hash,
        boot=str(uuid.uuid4()),
    )
    forged_row = env.rows(
        f"SELECT recorded_at FROM {TRAINERS} WHERE lease_id = CAST(:l AS uuid) AND pgid = 4343",
        l=t_lease.lease_id,
    )
    check(
        "T5",
        f"a raw INSERT naming recorded_at gets the database's time instead ({forged_at})",
        forged_at is None
        and len(forged_row) == 1
        and forged_row[0]["recorded_at"].year != 2000
        and before <= forged_row[0]["recorded_at"],
    )
    check(
        "T6",
        "another holder is refused stale_epoch",
        code_of(
            lambda: record(org_a, t_lease.lease_id, "t-other", t_lease.fencing_epoch, ident(5001))
        )
        == "stale_epoch",
    )
    check(
        "T7",
        "another fencing epoch is refused stale_epoch",
        code_of(
            lambda: record(
                org_a, t_lease.lease_id, "t-holder", t_lease.fencing_epoch + 1, ident(5002)
            )
        )
        == "stale_epoch",
    )
    t_rel = acquire(leases_a, "t-released", dev_id("tr"))
    leases_a.release(
        uuid.UUID(t_rel.lease_id), holder_ref="t-released", fencing_epoch=t_rel.fencing_epoch
    )
    check(
        "T8",
        "a released lease is refused lease_not_active",
        code_of(
            lambda: record(org_a, t_rel.lease_id, "t-released", t_rel.fencing_epoch, ident(5003))
        )
        == "lease_not_active",
    )
    jobs_a = SqlJobLeaseStore(factory, org_a, request_id="req-f1")
    t_job, _ = jobs_a.acquire("t-byoc", f"job-f1-t-{suffix}", "a" * 64)
    check(
        "T9",
        "a byoc_kubernetes lease is refused lease_not_active",
        code_of(
            lambda: record(org_a, t_job.lease_record_id, "t-byoc", t_job.fencing_epoch, ident(5004))
        )
        == "lease_not_active",
    )
    t_reaped = acquire(leases_a, "t-reaped", dev_id("trp"))
    with owner.begin() as conn:  # a claim row, as the reaper leaves it (triggers off: setup only)
        conn.execute(text("SET LOCAL session_replication_role = replica"))
        conn.execute(
            text(
                f"INSERT INTO {BEATS} (lease_id, organization_id, provider, holder_ref, fencing_epoch, "
                "interval_seconds, expiry_seconds, reap_request_id, reaped_at) VALUES (CAST(:l AS uuid), "
                "CAST(:o AS uuid), 'local_nvidia', :h, :e, 5, 10, 'claim-t-reaped', now())"
            ),
            {"l": t_reaped.lease_id, "o": str(org_a), "h": "t-reaped", "e": t_reaped.fencing_epoch},
        )
    check(
        "T9b",
        "an active lease already claimed for reaping (a reaped row) is refused lease_not_active",
        code_of(
            lambda: record(
                org_a, t_reaped.lease_id, "t-reaped", t_reaped.fencing_epoch, ident(5006)
            )
        )
        == "lease_not_active",
    )
    check(
        "T10",
        "another organization's lease is refused lease_not_found",
        code_of(
            lambda: record(org_b, t_lease.lease_id, "t-holder", t_lease.fencing_epoch, ident(5005))
        )
        == "lease_not_found",
    )
    check(
        "T11",
        "after the refusals only the two accepted rows exist",
        env.rows(f"SELECT count(*) AS n FROM {TRAINERS}")[0]["n"] == 2,
    )
    from_b = in_tenant(
        org_b, lambda s: trainers_for(s, TenantContext(org_b), uuid.UUID(t_lease.lease_id))
    )
    from_a = in_tenant(
        org_a, lambda s: trainers_for(s, TenantContext(org_a), uuid.UUID(t_lease.lease_id))
    )
    check(
        "T12",
        f"trainers_for from another organization returns [] (A sees {len(from_a)})",
        from_b == [] and len(from_a) == 2,
    )
    upd = env.app_fails(
        org_a,
        f"UPDATE {TRAINERS} SET pgid = 9999, leader_pid = 9999 WHERE lease_id = CAST(:l AS uuid)",
        l=t_lease.lease_id,
    )
    check(
        "T13",
        f"raw UPDATE as sovra_app is denied ({str(upd)[:70]})",
        upd is not None and "permission denied" in upd,
    )
    dele = env.app_fails(
        org_a, f"DELETE FROM {TRAINERS} WHERE lease_id = CAST(:l AS uuid)", l=t_lease.lease_id
    )
    check(
        "T14",
        f"raw DELETE as sovra_app is denied ({str(dele)[:70]})",
        dele is not None and "permission denied" in dele,
    )

    # ============================== G: the reap grace ==============================
    server_key = os.urandom(32)
    g_store = SqlHeartbeatStore(
        factory, org_a, settings=FAST, server_key=server_key, request_id="req-f1-g"
    )
    g_facts = SqlTrainerFacts(factory, org_a, settings=FAST, request_id="req-f1-g")
    project, job = str(uuid.uuid4()), str(uuid.uuid4())
    gb = acquire(leases_a, "g-beaten", dev_id("gb"))
    gb_binding = wh.LeaseBinding(
        organization_id=str(org_a),
        project_id=project,
        job_id=job,
        lease_id=gb.lease_id,
        provider="local_nvidia",
        holder_ref=gb.holder_ref,
        fencing_epoch=gb.fencing_epoch,
        worker_id="worker-g",
    )
    gb_beater = wh.Heartbeater(
        gb_binding,
        derive_lease_key(server_key, org_a, uuid.UUID(gb.lease_id), gb.fencing_epoch),
        g_store,
        interval_seconds=FAST.interval_seconds,
        expiry_seconds=FAST.expiry_seconds,
    )
    check("G1", "the beaten lease's beat is ACCEPTED", gb_beater.beat("running").ok)
    gu = acquire(leases_a, "g-unbeaten", dev_id("gu"))
    gb_row = env.rows(f"SELECT * FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)", l=gb.lease_id)[0]
    gu_acquired = lease_row(gu.lease_id)["acquired_at"]
    gb_id, gu_id = uuid.UUID(gb.lease_id), uuid.UUID(gu.lease_id)

    def claim_u() -> Any:
        return in_tenant(
            org_a,
            lambda s: claim_unbeaten(
                s, TenantContext(org_a), gu_id, provider="local_nvidia", settings=FAST, actor=ACTOR
            ),
        )

    check(
        "G2",
        "while both are live: lease_reap_due is False for the beaten and the never-beat lease",
        g_facts.reap_due(gb_id) is False and g_facts.reap_due(gu_id) is False,
    )
    # Into the grace window: past the expiry, before expiry + one interval.
    sleep_until(
        max(gb_row["expires_at"], gu_acquired + timedelta(seconds=FAST.expiry_seconds)), 1.0
    )
    now = db_now()
    in_grace = gb_row["expires_at"] <= now < gb_row["expires_at"] + timedelta(
        seconds=FAST.interval_seconds
    ) and gu_acquired + timedelta(seconds=FAST.expiry_seconds) <= now < gu_acquired + timedelta(
        seconds=FAST.expiry_seconds + FAST.interval_seconds
    )
    check("G3", f"the database clock is inside both grace windows ({now})", in_grace)
    check(
        "G4",
        "a beat row past expires_at but inside the grace: claim_reap is refused not_expired",
        code_of(lambda: g_store.claim(gb_id, "local_nvidia")) == "not_expired",
    )
    raw_claim = env.app_fails(
        org_a,
        f"UPDATE {BEATS} SET reaped_at = now(), reap_request_id = 'raw-f1' WHERE lease_id = CAST(:l AS uuid)",
        l=gb.lease_id,
    )
    check(
        "G5",
        f"...and the 0058 trigger refuses a raw claim too ({str(raw_claim)[:70]})",
        raw_claim is not None and "lease_heartbeat_not_expired" in raw_claim,
    )
    check(
        "G6",
        "...expired_leases does not list it",
        gb.lease_id not in [e.lease_id for e in g_store.expired("local_nvidia")],
    )
    check(
        "G7",
        "a never-beat lease past acquired_at + expiry, inside the grace: the unbeaten claim is refused not_expired",
        code_of(claim_u) == "not_expired",
    )
    raw_unbeaten = env.app_fails(
        org_a,
        f"INSERT INTO {BEATS} (lease_id, organization_id, provider, holder_ref, fencing_epoch, interval_seconds, expiry_seconds, reap_request_id, reaped_at) "
        "VALUES (CAST(:l AS uuid), CAST(:o AS uuid), 'local_nvidia', :h, :e, 5, 10, 'raw-f1', now())",
        l=gu.lease_id,
        o=str(org_a),
        h=gu.holder_ref,
        e=gu.fencing_epoch,
    )
    check(
        "G8",
        f"...and a raw claim insert is refused by the trigger ({str(raw_unbeaten)[:70]})",
        raw_unbeaten is not None and "lease_heartbeat_not_expired" in raw_unbeaten,
    )
    check(
        "G9",
        "...unbeaten_leases does not list it yet",
        gu.lease_id not in g_store.unbeaten("local_nvidia"),
    )
    check(
        "G10",
        "inside the grace lease_reap_due is still False for both",
        g_facts.reap_due(gb_id) is False and g_facts.reap_due(gu_id) is False,
    )
    sleep_until(
        max(
            gb_row["expires_at"] + timedelta(seconds=FAST.interval_seconds),
            gu_acquired + timedelta(seconds=FAST.expiry_seconds + FAST.interval_seconds),
        ),
        1.0,
    )
    check(
        "G11",
        "past the grace lease_reap_due is True for both",
        g_facts.reap_due(gb_id) is True and g_facts.reap_due(gu_id) is True,
    )
    listed = {e.lease_id: e for e in g_store.expired("local_nvidia")}
    check(
        "G12",
        "past the grace expired_leases lists the beaten lease, unclaimed",
        gb.lease_id in listed and not listed[gb.lease_id].claimed,
    )
    check(
        "G13",
        "...and unbeaten_leases lists the never-beat one",
        gu.lease_id in g_store.unbeaten("local_nvidia"),
    )
    claimed = None
    try:
        claimed = g_store.claim(gb_id, "local_nvidia")
    except wh.HeartbeatRefused as refused:
        print(f"claim refused {refused.code}")
    check(
        "G14",
        "past the grace claim_reap claims the beaten lease",
        claimed is not None and claimed.claimed,
    )
    u_claimed: Any = None
    try:
        u_claimed = claim_u()
    except UnbeatenClaimError as refused:
        print(f"unbeaten claim refused {refused.code}")
    check(
        "G15",
        "past the grace the unbeaten claim is accepted",
        u_claimed is not None and u_claimed.lease_id == gu.lease_id,
    )

    # ============================== B3: release bound to holder + epoch ==============================
    b3 = acquire(leases_a, "b3-holder", dev_id("b3"))
    b3_id = uuid.UUID(b3.lease_id)

    def release_local(holder: str, epoch: int) -> Any:
        return in_tenant(
            org_a,
            lambda s: (
                release_device_lease(
                    s, TenantContext(org_a), ACTOR, b3_id, holder_ref=holder, fencing_epoch=epoch
                ).already_released
            ),
        )

    check(
        "B3-1",
        "release_device_lease with a wrong holder is lease_holder_mismatch",
        code_of(lambda: release_local("b3-other", b3.fencing_epoch)) == "lease_holder_mismatch",
    )
    check(
        "B3-2",
        "...with a stale epoch is stale_epoch",
        code_of(lambda: release_local("b3-holder", b3.fencing_epoch - 1)) == "stale_epoch",
    )
    r = lease_row(b3.lease_id)
    check(
        "B3-3",
        "...the row is unchanged and still active",
        r["state"] == "active" and r["released_at"] is None and r["holder_ref"] == "b3-holder",
    )
    first_release = release_local("b3-holder", b3.fencing_epoch)
    r = lease_row(b3.lease_id)
    check(
        "B3-4",
        "the right holder and epoch release it",
        first_release is False and r["state"] == "released" and r["released_at"] is not None,
    )
    check(
        "B3-5", "a replay is already_released", release_local("b3-holder", b3.fencing_epoch) is True
    )
    check(
        "B3-6",
        "after the release a stale epoch is still stale_epoch (whatever the state)",
        code_of(lambda: release_local("b3-holder", b3.fencing_epoch + 1)) == "stale_epoch",
    )

    bj, _ = jobs_a.acquire("b3-byoc", f"job-f1-b3-{suffix}", "b" * 64)
    bj_id = uuid.UUID(bj.lease_record_id)

    def release_job(holder: str, epoch: int) -> Any:
        return in_tenant(
            org_a,
            lambda s: (
                release_job_lease(
                    s, TenantContext(org_a), ACTOR, bj_id, holder_ref=holder, fencing_epoch=epoch
                ).already_released
            ),
        )

    check(
        "B3-7",
        "release_job_lease with a wrong holder is lease_holder_mismatch",
        code_of(lambda: release_job("b3-other", bj.fencing_epoch)) == "lease_holder_mismatch",
    )
    check(
        "B3-8",
        "...with a stale epoch is stale_epoch",
        code_of(lambda: release_job("b3-byoc", bj.fencing_epoch + 7)) == "stale_epoch",
    )
    r = lease_row(bj.lease_record_id)
    check(
        "B3-9",
        "...the byoc row is unchanged and still active",
        r["state"] == "active" and r["released_at"] is None,
    )
    first_job = release_job("b3-byoc", bj.fencing_epoch)
    check(
        "B3-10",
        "the right holder and epoch release the byoc lease",
        first_job is False and lease_row(bj.lease_record_id)["state"] == "released",
    )
    check(
        "B3-11",
        "a byoc replay is already_released",
        release_job("b3-byoc", bj.fencing_epoch) is True,
    )
    check(
        "B3-12",
        "the worker binding maps them to the same codes (SqlLeaseStore / SqlJobLeaseStore)",
        code_of(
            lambda: leases_a.release(b3_id, holder_ref="b3-other", fencing_epoch=b3.fencing_epoch)
        )
        == "lease_holder_mismatch"
        and code_of(
            lambda: jobs_a.release(bj_id, holder_ref="b3-byoc", fencing_epoch=bj.fencing_epoch + 7)
        )
        == "stale_epoch",
    )
    check(
        "B3-13",
        "another organization releasing A's lease reads lease_not_found",
        code_of(
            lambda: leases_b.release(b3_id, holder_ref="b3-holder", fencing_epoch=b3.fencing_epoch)
        )
        == "lease_not_found",
    )

    # ============================== W: one first-beat window per lease ==============================
    # Control-plane ruling on FTF-0809-P2's review: the window is the lease's own (stored at
    # acquire); neither a claim's nor a beat's expiry_seconds can move it.
    def age_lease(lease_id: str, seconds: float) -> None:
        """Setup only: the lease was acquired `seconds` ago (owner, one-way trigger off)."""
        with owner.begin() as conn:
            conn.execute(text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                text(
                    f"UPDATE {LEASES} SET acquired_at = now() - make_interval(secs => :s) "
                    "WHERE id = CAST(:l AS uuid)"
                ),
                {"s": seconds, "l": lease_id},
            )

    w_window = 20
    short = HeartbeatSettings(interval_seconds=5, expiry_seconds=10)  # a shorter-configured host
    leases_w = SqlLeaseStore(factory, org_a, request_id="req-f1-w", first_beat_seconds=w_window)
    col = {
        p: env.rows(
            "SELECT has_column_privilege('sovra_app', :t, 'first_beat_seconds', :p) AS ok",
            t=LEASES,
            p=p,
        )[0]["ok"]
        for p in ("INSERT", "UPDATE")
    }
    w_default = acquire(
        SqlLeaseStore(factory, org_a, request_id="req-f1-w0"), "w-dflt", dev_id("wd")
    )
    check(
        "W1",
        f"sovra_app may name the window on INSERT but never UPDATE it ({col}); a lease acquired "
        "without one gets the safest value, 1800",
        col == {"INSERT": True, "UPDATE": False}
        and lease_row(w_default.lease_id)["first_beat_seconds"] == 1800,
    )
    ws = acquire(leases_w, "w-short", dev_id("ws"))
    owner_err = env.owner_fails(
        f"UPDATE {LEASES} SET first_beat_seconds = 10 WHERE id = CAST(:l AS uuid)", l=ws.lease_id
    )
    check(
        "W2",
        f"the window is stored at acquire ({w_window}) and even the owner cannot change it "
        f"({str(owner_err)[:60]})",
        lease_row(ws.lease_id)["first_beat_seconds"] == w_window
        and owner_err is not None
        and "compute_device_lease_immutable" in owner_err,
    )

    def claim_short(lease_id: str) -> Any:
        return in_tenant(
            org_a,
            lambda s: claim_unbeaten(
                s,
                TenantContext(org_a),
                uuid.UUID(lease_id),
                provider="local_nvidia",
                settings=short,
                actor=ACTOR,
            ),
        )

    age_lease(ws.lease_id, 16)  # past the claimant's 10 + 5, inside the lease's 20 + 5
    check(
        "W3",
        "a claim with a shorter expiry than the lease's window is refused not_expired",
        code_of(lambda: claim_short(ws.lease_id)) == "not_expired"
        and env.rows(
            f"SELECT count(*) AS n FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)", l=ws.lease_id
        )[0]["n"]
        == 0,
    )
    age_lease(ws.lease_id, w_window + short.interval_seconds + 1)
    check(
        "W4",
        "...and accepted once the lease's own window plus the grace has passed",
        code_of(lambda: claim_short(ws.lease_id)) is None
        and env.rows(
            f"SELECT reaped_at FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)", l=ws.lease_id
        )[0]["reaped_at"]
        is not None,
    )
    wb = acquire(leases_w, "w-beat", dev_id("wb"))
    age_lease(wb.lease_id, 16)  # past a 10 s beat expiry, inside the lease's 20 s window
    w_server_key = os.urandom(32)
    w_store = SqlHeartbeatStore(
        factory, org_a, settings=short, server_key=w_server_key, request_id="req-f1-w"
    )
    w_beater = wh.Heartbeater(
        wh.LeaseBinding(
            organization_id=str(org_a),
            project_id=str(uuid.uuid4()),
            job_id=str(uuid.uuid4()),
            lease_id=wb.lease_id,
            provider="local_nvidia",
            holder_ref=wb.holder_ref,
            fencing_epoch=wb.fencing_epoch,
            worker_id="worker-w",
        ),
        derive_lease_key(w_server_key, org_a, uuid.UUID(wb.lease_id), wb.fencing_epoch),
        w_store,
        interval_seconds=short.interval_seconds,
        expiry_seconds=short.expiry_seconds,
    )
    try:
        w_beater.beat("starting")
        w_beat: str | None = None
    except (wh.LeaseLost, wh.HeartbeatRefused) as refused:
        w_beat = refused.code
    check(
        "W5",
        f"a first beat inside the lease's window is accepted even with a shorter beat expiry ({w_beat})",
        w_beat is None
        and env.rows(
            f"SELECT job_id FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)", l=wb.lease_id
        )[0]["job_id"]
        is not None,
    )
    age_lease(wb.lease_id, w_window + short.interval_seconds + 1)
    lost = code_of(lambda: claim_short(wb.lease_id))
    wb_row = env.rows(
        f"SELECT job_id, reaped_at FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)", l=wb.lease_id
    )
    check(
        "W6",
        f"...and wins against the short claim, which is refused ({lost}); the beat row stands",
        lost == "lease_has_heartbeat"
        and len(wb_row) == 1
        and wb_row[0]["job_id"] is not None
        and wb_row[0]["reaped_at"] is None
        and lease_row(wb.lease_id)["state"] == "active",
    )

    wr = acquire(leases_w, "w-due", dev_id("wr"))
    w_facts = SqlTrainerFacts(factory, org_a, settings=short, request_id="req-f1-w")
    age_lease(wr.lease_id, 16)  # past the server's 10 + 5, inside the lease's 20 + 5
    due_early = w_facts.reap_due(uuid.UUID(wr.lease_id))
    age_lease(wr.lease_id, w_window + short.interval_seconds + 1)
    check(
        "W8",
        "lease_reap_due (the no-trainer rule of terminate-verified, reconcile and the sweep) "
        f"judges a never-beaten lease by its own window, not the server's shorter expiry "
        f"({due_early} at 16 s; then {w_facts.reap_due(uuid.UUID(wr.lease_id))})",
        due_early is False and w_facts.reap_due(uuid.UUID(wr.lease_id)) is True,
    )

    # ============================== S: the sweep kills and verifies too ==============================
    # The fourth caller of local termination (FTF-0809-P2's `device-lease sweep`) goes through the
    # same kill-and-verify as terminate-verified, reconcile and reap-expired: a real child process
    # as the never-beaten lease's trainer, the simulated nvidia-smi listing it while it lives.
    s_env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,
        "SOVRA_HEARTBEAT_INTERVAL_SECONDS": str(FAST.interval_seconds),
        "SOVRA_HEARTBEAT_EXPIRY_SECONDS": str(FAST.expiry_seconds),
    }
    leases_s = SqlLeaseStore(
        factory, org_s, request_id="req-f1-s", first_beat_seconds=FAST.expiry_seconds
    )

    def sweep(host: ScriptedHost) -> tuple[int, dict[str, str], dict[str, Any]]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(
                ["device-lease", "sweep", "--organization-id", str(org_s), "--max-attempts", "1"],
                s_env,
                host=cast(Any, host),
            )
        found: dict[str, str] = {}
        last: dict[str, Any] = {}
        for line in out.getvalue().splitlines():
            if line.startswith("{"):
                parsed = json.loads(line)
                last = parsed.get("last", parsed)  # the run summary carries the last pass
                for org_entry in last.get("organizations") or []:
                    for f in org_entry.get("findings", []):
                        found[f["lease_id"]] = f["classification"]
        # the alert events (content-free, one JSON line each on stderr)
        last["_events"] = [
            json.loads(line)
            for line in err.getvalue().splitlines()
            if line.startswith("{") and "alert" in line
        ]
        return rc, found, last

    def records(lease_id: str) -> list[str]:
        return [
            r["state"]
            for r in env.rows(
                "SELECT state FROM compute_reconciliation_records WHERE lease_id = :l "
                "ORDER BY updated_at",
                l=lease_id,
            )
        ]

    s_children: list[subprocess.Popen[bytes]] = []

    def child() -> tuple[subprocess.Popen[bytes], pi.TrainerIdentity]:
        proc = subprocess.Popen(["sleep", "300"], start_new_session=True)
        s_children.append(proc)
        identity = pi.identity_of(proc.pid)
        assert identity is not None, "this host's identity must be readable for the S proof"
        return proc, identity

    try:
        # hex-only UUIDs: FTF-0809-P3's GPU check reads them as nvidia-smi prints them
        s_dev1, s_dev2 = f"GPU-{uuid.uuid4()}", f"GPU-{uuid.uuid4()}"
        s1 = acquire(leases_s, "s-live", s_dev1)
        trainer, s1_identity = child()
        s1_rec = code_of(
            lambda: record(org_s, s1.lease_id, "s-live", s1.fencing_epoch, s1_identity)
        )
        age_lease(s1.lease_id, 60)
        host1 = ScriptedHost(
            [s_dev1, s_dev2], [(s_dev1, trainer.pid, s1_identity.leader_start_ticks)]
        )
        rc, found, line1 = sweep(host1)
        wait_for(lambda: trainer.poll() is not None, 15)
        check(
            "S1",
            f"sweep, a never-beaten lease whose recorded trainer is alive ({s1_rec}): the trainer is "
            f"killed (SIGTERM) and verified gone, the device probed free, only then the lease "
            f"released ({rc} {found.get(s1.lease_id)} {trainer.returncode} {records(s1.lease_id)})",
            s1_rec is None
            and found.get(s1.lease_id) == "unbeaten_cleared"
            and trainer.returncode == -signal.SIGTERM
            and lease_row(s1.lease_id)["state"] == "released"
            and records(s1.lease_id)[-1:] == ["CLEARED"]
            and ("query-compute-apps", False) in [(c[0], c[2]) for c in host1.calls],
        )
        s2 = acquire(leases_s, "s-stray", s_dev2)
        recorded, s2_identity = child()
        stray, stray_identity = child()  # a live process on the device the lease never recorded
        s2_rec = code_of(
            lambda: record(org_s, s2.lease_id, "s-stray", s2.fencing_epoch, s2_identity)
        )
        age_lease(s2.lease_id, 60)
        host2 = ScriptedHost(
            [s_dev1, s_dev2], [(s_dev2, stray.pid, stray_identity.leader_start_ticks)]
        )
        rc, found, line2 = sweep(host2)
        wait_for(lambda: recorded.poll() is not None, 15)
        check(
            "S2",
            f"sweep while another live process holds the device ({s2_rec}): the recorded trainer is "
            f"killed, but the lease is NOT released while the device is in use; its record is "
            f"RECONCILIATION_REQUIRED ({rc} {found.get(s2.lease_id)} {records(s2.lease_id)})",
            s2_rec is None
            and recorded.returncode == -signal.SIGTERM
            and stray.poll() is None
            and found.get(s2.lease_id) == "orphan_unresolved"
            and lease_row(s2.lease_id)["state"] == "active"
            and records(s2.lease_id)[-1:] == ["RECONCILIATION_REQUIRED"],
        )
        alerts2 = line2.get("_events") or []
        check(
            "S2b",
            f"...the unresolved lease alerts, and the GPU check counts its still-leased device as "
            f"attributed ({line2.get('gpu_processes')} {[(a.get('event'), a.get('lease_id')) for a in alerts2]})",
            any(a.get("lease_id") == s2.lease_id for a in alerts2)
            and line2.get("gpu_processes") == {"check": "checked", "unattributed_devices": 0},
        )
        stray.kill()
        stray.wait(15)
        rc, found, line3 = sweep(host2)
        check(
            "S3",
            f"...once that process is gone, the next sweep releases it ({rc} {found.get(s2.lease_id)} "
            f"{records(s2.lease_id)})",
            found.get(s2.lease_id) == "unbeaten_cleared"
            and lease_row(s2.lease_id)["state"] == "released"
            and records(s2.lease_id)[-1:] == ["CLEARED"],
        )
        check(
            "S1b",
            f"the periodic sweep's GPU check (FTF-0809-P3) after each verified release: no "
            f"unattributed process ({line1.get('gpu_processes')} {line3.get('gpu_processes')})",
            line1.get("gpu_processes") == {"check": "checked", "unattributed_devices": 0}
            and line3.get("gpu_processes") == {"check": "checked", "unattributed_devices": 0},
        )
        late, late_identity = child()  # a process on a device whose lease was just released
        host4 = ScriptedHost(
            [s_dev1, s_dev2], [(s_dev1, late.pid, late_identity.leader_start_ticks)]
        )
        rc, found, line4 = sweep(host4)
        unattributed = [
            a
            for a in line4.get("_events") or []
            if a.get("event") == "sweeper_alert" and a.get("code") == "unattributed_gpu_process"
        ]
        check(
            "S4",
            f"a live process on a device no active lease holds is alerted unattributed_gpu_process "
            f"(its UUID only) and never killed ({line4.get('gpu_processes')} {unattributed})",
            [a.get("device_uuid") for a in unattributed] == [s_dev1]
            and line4.get("gpu_processes") == {"check": "checked", "unattributed_devices": 1}
            and late.poll() is None,
        )
    finally:
        for proc in s_children:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)

    # ============================== R: the certifier's repro ==============================
    scratch = Path(tempfile.mkdtemp(prefix="ftf0802f1-"))
    worker_script = scratch / "f1_worker.py"
    worker_script.write_text(WORKER_SOURCE)
    r_key = os.urandom(32)
    procs: list[subprocess.Popen[bytes]] = []
    tracked: list[tuple[int, int]] = []  # (pid, start ticks) of every trainer/grandchild seen
    groups: list[pi.TrainerIdentity] = []  # every recorded trainer group

    cli_env = {
        **os.environ,
        "SOVRA_DATABASE_URL": app_url,  # the worker's app-role URL, as the 0802 proof runs the CLI
        "SOVRA_HEARTBEAT_INTERVAL_SECONDS": str(R_SETTINGS.interval_seconds),
        "SOVRA_HEARTBEAT_EXPIRY_SECONDS": str(R_SETTINGS.expiry_seconds),
    }

    def run_cli(argv: list[str], host: ScriptedHost) -> tuple[int, dict[str, Any]]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv, cli_env, host=host)
        try:
            return rc, json.loads(out.getvalue())
        except ValueError:
            return rc, {"stdout": out.getvalue()[-300:], "stderr": err.getvalue()[-500:]}

    def reap(org: uuid.UUID, host: ScriptedHost, *extra: str) -> tuple[int, dict[str, Any]]:
        return run_cli(
            ["device-lease", "reap-expired", "--organization-id", str(org), *extra], host
        )

    def entries(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {e["lease_id"]: e for e in report.get("entries", [])}

    def start_worker(tag: str, org: uuid.UUID, dev: str) -> dict[str, Any]:
        work = scratch / tag
        work.mkdir()
        wenv = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": f"{ROOT}:{API_ROOT}",
            "F1_WORK": str(work),
            "F1_ORG": str(org),
            "F1_APP_URL": app_url,
            "F1_KEY": r_key.hex(),
            "F1_DEVICE": dev,
            "F1_HOLDER": f"holder-{tag}",
            "F1_PROJECT": str(uuid.uuid4()),
            "F1_JOB": str(uuid.uuid4()),
            "F1_INTERVAL": str(R_SETTINGS.interval_seconds),
            "F1_EXPIRY": str(R_SETTINGS.expiry_seconds),
        }
        with open(work / "worker.log", "wb") as log:
            proc = subprocess.Popen(  # noqa: S603
                [sys.executable, str(worker_script)],
                cwd=str(ROOT),
                env=wenv,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        procs.append(proc)

        def ready() -> bool:
            files = [work / n for n in ("LEASE", "TRAINERPID", "GRANDPID")]
            return (
                all(f.exists() and f.read_text().strip() for f in files) or proc.poll() is not None
            )

        wait_for(ready, 60)
        info: dict[str, Any] = {"proc": proc, "work": work, "dev": dev, "org": org}
        try:
            info.update(json.loads((work / "LEASE").read_text()))
            info["trainer"] = int((work / "TRAINERPID").read_text().strip())
            info["grand"] = int((work / "GRANDPID").read_text().strip())
        except (OSError, ValueError):
            print((work / "worker.log").read_text(errors="replace")[-2000:])
            return info
        for key in ("trainer", "grand"):
            stat = pi.read_stat(info[key])
            info[key + "_ticks"] = -1 if stat is None else stat.start_ticks
            tracked.append((info[key], info[key + "_ticks"]))
        recorded = env.rows(
            f"SELECT host_id, boot_id, pgid, leader_pid, leader_start_ticks FROM {TRAINERS} WHERE lease_id = CAST(:l AS uuid)",
            l=info["lease_id"],
        )
        info["recorded"] = recorded
        if len(recorded) == 1:
            identity = pi.TrainerIdentity(**recorded[0])
            info["identity"] = identity
            groups.append(identity)
        seqs: set[int] = set()

        def beats() -> bool:
            found = env.rows(
                f"SELECT seq FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)", l=info["lease_id"]
            )
            if found and found[0]["seq"] is not None:
                seqs.add(found[0]["seq"])
            return len(seqs) >= 3 or proc.poll() is not None

        # The worker's first beat plus two the supervisor sends while the trainer runs.
        wait_for(beats, 4 * R_SETTINGS.interval_seconds + 10, step=0.2)
        info["seqs"] = sorted(seqs)
        return info

    def trainer_alive(info: dict[str, Any]) -> bool:
        return alive(info["trainer"], info["trainer_ticks"])

    def grand_alive(info: dict[str, Any]) -> bool:
        return alive(info["grand"], info["grand_ticks"])

    def both_dead(info: dict[str, Any]) -> bool:
        return not trainer_alive(info) and not grand_alive(info)

    def orphan(info: dict[str, Any]) -> bool:
        """SIGKILL the guard (the session leader recorded as pgid), then the worker. The worker is
        stopped first: otherwise its own `_run_child` cleanup (killpg on the guard's death) would
        kill the group before the worker's SIGKILL lands -- the scenario is both dying abruptly."""
        proc = info["proc"]
        guard = info["identity"].leader_pid
        os.kill(proc.pid, signal.SIGSTOP)
        if alive(guard, info["identity"].leader_start_ticks):
            os.kill(guard, signal.SIGKILL)
        guard_dead = wait_for(lambda: not alive(guard, info["identity"].leader_start_ticks), 5)
        proc.kill()
        proc.wait(10)
        return guard_dead

    def lease_state(lease_id: str) -> str:
        return lease_row(lease_id)["state"]

    def last_expiry(lease_id: str) -> datetime:
        return env.rows(
            f"SELECT expires_at FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)", l=lease_id
        )[0]["expires_at"]

    def busy_code(org: uuid.UUID, dev: str, holder: str) -> tuple[str | None, Any]:
        store = SqlLeaseStore(
            factory, org, request_id="req-f1-r", first_beat_seconds=R_SETTINGS.expiry_seconds
        )
        got: list[Any] = []
        code = code_of(lambda: got.append(acquire(store, holder, dev)))
        return code, (got[0] if got else None)

    try:
        # ---- R1: the worker dies; the parent-death guard kills the trainer group ----
        r1 = start_worker("r1", org_r1, dev_id("r1"))
        ok1 = "identity" in r1 and len(r1.get("seqs", [])) >= 3 and r1["proc"].poll() is None
        check(
            "R1-1",
            f"the worker acquired, recorded its trainer group and the supervisor sent two more accepted beats (seqs {r1.get('seqs')}, recorded {len(r1.get('recorded', []))})",
            ok1 and trainer_alive(r1) and grand_alive(r1),
        )
        r1_row = (
            env.rows(
                f"SELECT seq, last_state, interval_seconds, expiry_seconds FROM {BEATS} WHERE lease_id = CAST(:l AS uuid)",
                l=r1["lease_id"],
            )
            if ok1
            else []
        )
        check(
            "R1-1b",
            f"at interval 5 / expiry 10 the supervised worker made at least two accepted supervisor beats and still holds its lease ({r1_row})",
            ok1
            and r1["proc"].poll() is None
            and len(r1_row) == 1
            and (r1_row[0]["interval_seconds"], r1_row[0]["expiry_seconds"]) == (5, 10)
            and r1_row[0]["last_state"] == "running"
            and len([q for q in r1["seqs"] if q > r1["seqs"][0]]) >= 2
            and r1_row[0]["seq"] >= r1["seqs"][2],
        )
        check(
            "R1-2",
            "the recorded group is the guard's: session leader, pgid == leader pid, trainer and grandchild in it",
            ok1
            and r1["identity"].pgid == r1["identity"].leader_pid
            and getattr(pi.read_stat(r1["trainer"]), "pgrp", None) == r1["identity"].pgid
            and getattr(pi.read_stat(r1["grand"]), "pgrp", None) == r1["identity"].pgid,
        )
        killed_at = time.monotonic()
        r1["proc"].kill()
        r1["proc"].wait(10)
        gone = wait_for(lambda: both_dead(r1), GUARD_GRACE + 5) if ok1 else False
        check(
            "R1-3",
            f"SIGKILL of the worker: trainer and grandchild dead within the guard grace + 5 s ({time.monotonic() - killed_at:.1f} s)",
            gone,
        )

        # ---- R2: worker AND guard die; the trainer survives orphaned; the reaper kills, verifies, releases ----
        r2_dev = dev_id("r2")
        r2 = start_worker("r2", org_r2, r2_dev)
        ok2 = "identity" in r2 and len(r2.get("seqs", [])) >= 3 and r2["proc"].poll() is None
        check(
            "R2-1",
            f"the second worker runs and beats (seqs {r2.get('seqs')})",
            ok2 and trainer_alive(r2),
        )
        if ok2:
            guard_dead = orphan(r2)
            time.sleep(1.0)
            check(
                "R2-2",
                "worker and guard SIGKILLed: the trainer and grandchild survive orphaned",
                guard_dead
                and r2["proc"].returncode is not None
                and trainer_alive(r2)
                and grand_alive(r2),
            )
            host2 = ScriptedHost([r2_dev], [(r2_dev, r2["trainer"], r2["trainer_ticks"])])
            probe = host2.run(
                ("nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"), 5
            )
            check(
                "R2-3",
                "the scripted compute-apps probe lists the device with the living trainer's pid",
                probe.stdout.strip() == f"{r2_dev}, {r2['trainer']}",
            )
            rc, early = reap(org_r2, host2)
            check(
                "R2-4",
                f"before the expiry reap-expired releases nothing ({rc} {early.get('entries')})",
                r2["lease_id"] not in entries(early)
                and lease_state(r2["lease_id"]) == "active"
                and trainer_alive(r2),
            )
            code, _ = busy_code(org_r2, r2_dev, "holder-r2-intruder")
            check(
                "R2-5",
                f"while the trainer lives a new acquire on the device is refused device_busy ({code})",
                code == "device_busy",
            )
            expiry = last_expiry(r2["lease_id"])
            sleep_until(expiry, 1.0)
            in_window = db_now() < expiry + timedelta(seconds=R_SETTINGS.interval_seconds)
            rc, grace = reap(org_r2, host2)
            check(
                "R2-6",
                f"past the expiry but inside the grace reap-expired still releases nothing ({in_window}; {rc} {grace.get('entries')})",
                in_window
                and r2["lease_id"] not in entries(grace)
                and lease_state(r2["lease_id"]) == "active"
                and trainer_alive(r2)
                and grand_alive(r2),
            )
            sleep_until(expiry + timedelta(seconds=R_SETTINGS.interval_seconds), 1.0)
            host2.calls.clear()
            rc, reaped = reap(org_r2, host2)
            entry = entries(reaped).get(r2["lease_id"], {})
            check(
                "R2-7",
                f"past expiry + grace reap-expired terminates it CLEARED ({rc} {reaped.get('status')} {entry.get('status')} {entry.get('code')})",
                rc == 0 and reaped.get("status") == "REAPED" and entry.get("status") == "CLEARED",
            )
            check("R2-8", "...the trainer AND the grandchild are dead", both_dead(r2))
            row2 = lease_row(r2["lease_id"])
            probes = [c for c in host2.calls if c[0] == "query-compute-apps"]
            check(
                "R2-9",
                "...the lease is released, and only after the device probe saw no process (the kill was verified first)",
                row2["state"] == "released"
                and row2["released_at"] is not None
                and len(probes) >= 1
                and probes[-1][2] is False
                and row2["released_at"].timestamp() >= probes[-1][1],
            )
            records = env.rows(
                "SELECT state, pending_charges_open FROM compute_reconciliation_records WHERE lease_id = :l",
                l=r2["lease_id"],
            )
            check(
                "R2-10",
                f"...the reconciliation record is CLEARED with no open charge ({records})",
                records == [{"state": "CLEARED", "pending_charges_open": False}],
            )
            code, again = busy_code(org_r2, r2_dev, "holder-r2-next")
            check(
                "R2-11",
                f"a new acquire on that device now succeeds at a larger epoch ({code}; {getattr(again, 'fencing_epoch', None)} > {r2['fencing_epoch']})",
                code is None and again is not None and again.fencing_epoch > r2["fencing_epoch"],
            )
        else:
            print((r2["work"] / "worker.log").read_text(errors="replace")[-2000:])

        # ---- R3: the device is not on this host; the lease stays held, the charge open ----
        r3_dev = dev_id("r3")
        r3 = start_worker("r3", org_r3, r3_dev)
        ok3 = "identity" in r3 and len(r3.get("seqs", [])) >= 3 and r3["proc"].poll() is None
        check(
            "R3-1",
            f"the third worker runs and beats (seqs {r3.get('seqs')})",
            ok3 and trainer_alive(r3),
        )
        if ok3:
            guard_dead = orphan(r3)
            time.sleep(1.0)
            check(
                "R3-2",
                "worker and guard SIGKILLed: the trainer survives orphaned",
                guard_dead and trainer_alive(r3),
            )
            host3 = ScriptedHost(
                [dev_id("elsewhere")], [(r3_dev, r3["trainer"], r3["trainer_ticks"])]
            )
            sleep_until(
                last_expiry(r3["lease_id"]) + timedelta(seconds=R_SETTINGS.interval_seconds), 1.0
            )
            rc, report3 = reap(org_r3, host3, "--max-attempts", "1")
            entry = entries(report3).get(r3["lease_id"], {})
            check(
                "R3-3",
                f"reap-expired on a host without the device: RECONCILIATION_REQUIRED ({rc} {entry.get('status')} {entry.get('code')})",
                rc != 0 and entry.get("status") == "RECONCILIATION_REQUIRED",
            )
            check("R3-4", "...the lease stays held", lease_state(r3["lease_id"]) == "active")
            records = env.rows(
                "SELECT state, pending_charges_open FROM compute_reconciliation_records WHERE lease_id = :l",
                l=r3["lease_id"],
            )
            check(
                "R3-5",
                f"...the record is RECONCILIATION_REQUIRED with the charge open ({records})",
                records == [{"state": "RECONCILIATION_REQUIRED", "pending_charges_open": True}],
            )
            check(
                "R3-6",
                "...nothing on this host was touched: the trainer still runs, no compute-apps probe was needed",
                trainer_alive(r3)
                and grand_alive(r3)
                and not [c for c in host3.calls if c[0] == "query-compute-apps"],
            )
            code, _ = busy_code(org_r3, r3_dev, "holder-r3-intruder")
            check("R3-7", f"a new acquire on the device is refused ({code})", code == "device_busy")
            # Clean up the orphaned trainer ourselves (the lease stays held, as asserted).
            pi.signal_members(r3["identity"], signal.SIGKILL)
            check(
                "R3-8",
                "cleanup: the orphaned trainer group is killed",
                wait_for(lambda: both_dead(r3), 10),
            )

            # ---- R4: the local terminate refuses a stale epoch and a wrong holder ----
            base = [
                "device-lease",
                "terminate",
                "--organization-id",
                str(org_r3),
                "--lease-id",
                r3["lease_id"],
            ]
            rc, stale = run_cli(
                [
                    *base,
                    "--holder-ref",
                    r3["holder_ref"],
                    "--fencing-epoch",
                    str(r3["fencing_epoch"] + 1),
                ],
                host3,
            )
            check(
                "R4-1",
                f"terminate with a wrong epoch is refused stale_epoch ({rc} {stale})",
                rc != 0 and stale.get("status") == "REFUSED" and stale.get("code") == "stale_epoch",
            )
            rc, wrong = run_cli(
                [
                    *base,
                    "--holder-ref",
                    "holder-somebody-else",
                    "--fencing-epoch",
                    str(r3["fencing_epoch"]),
                ],
                host3,
            )
            check(
                "R4-2",
                f"terminate with a wrong holder is refused lease_holder_mismatch ({rc} {wrong})",
                rc != 0
                and wrong.get("status") == "REFUSED"
                and wrong.get("code") == "lease_holder_mismatch",
            )
            rc, blocked = run_cli(
                [
                    *base,
                    "--holder-ref",
                    r3["holder_ref"],
                    "--fencing-epoch",
                    str(r3["fencing_epoch"]),
                ],
                host3,
            )
            check(
                "R4-3",
                f"the right holder and epoch on a host without the device is BLOCKED lease_on_another_host ({rc} {blocked})",
                rc != 0
                and blocked.get("status") == "BLOCKED"
                and blocked.get("code") == "lease_on_another_host",
            )
            check(
                "R4-4",
                "...nothing is released",
                lease_state(r3["lease_id"]) == "active"
                and lease_row(r3["lease_id"])["released_at"] is None,
            )
        else:
            print((r3["work"] / "worker.log").read_text(errors="replace")[-2000:])
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)
        for identity in groups:
            pi.signal_members(identity, signal.SIGKILL)
        for pid, ticks in tracked:
            if alive(pid, ticks):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        wait_for(lambda: not any(alive(pid, ticks) for pid, ticks in tracked), 10)
        shutil.rmtree(scratch, ignore_errors=True)
    check(
        "R-end",
        "no process this proof started is left alive",
        not any(alive(pid, ticks) for pid, ticks in tracked),
    )

    # ============================== W7: migrated rows get the safest window ==============================
    done = p2._alembic(["downgrade", PARENT], migration_url)
    up = p2._alembic(["upgrade", "head"], migration_url)
    windows = env.rows(
        f"SELECT count(*) AS n, count(*) FILTER (WHERE first_beat_seconds <> 1800) AS other "
        f"FROM {LEASES}"
    )[0]
    check(
        "W7",
        f"a lease row from before 0058 (round trip through {PARENT}) gets the maximum window, "
        f"1800 ({windows})",
        done.returncode == 0 and up.returncode == 0 and windows["n"] > 0 and windows["other"] == 0,
    )
    _finish()


if __name__ == "__main__":
    main()
